import json
import html
import logging
import os
import re
import sqlite3
import time
from urllib.parse import urlsplit
from collections import Counter, OrderedDict, defaultdict
from threading import Event, Lock
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as MediaTimeout
from io import BytesIO
from typing import NamedTuple
from wx_files import atomic_write

from runtime import STATE
from wx_crypto.mention_metadata import parse_source_mentions
from wx_crypto.reader_snapshot import CONTACT, clear_snapshots, fingerprint, message_table, read_keys, snapshot
from wx_crypto.message_content import Payloads, decode_text, strip_sender_prefix, xml_node
from wx_crypto.sqlcipher_snapshot import SnapshotError
from wx_document import IMAGE_SUFFIXES, MAX_MP4_BYTES, MAX_MP4_FILE_BYTES, valid_title
from wx_crypto.app_metadata import document_metadata, finder_card, finder_details, xml_int
from wx_media import (WXGF_UNAVAILABLE, cache_emoticon, cache_image, cache_image_file,
                      cache_pending_mp4, cached_emoticon_path, media_keys, video_files)

EMOTICON_DB = "emoticon/emoticon.db"
GROUP_MEDIA_WAIT = 0.65
GROUP_MEDIA_WORKERS = 4
GROUP_MEDIA_QUEUE = 24
RECALL_WINDOW = 300
_SHARD = re.compile(r"message_[0-9]+\.db")
_TABLE = re.compile(r"Msg_[0-9a-f]{32}")
RECALL = object()
SERVER_ID = object()
MAX_RECORD_ITEMS = 30
MAX_FORWARD_VIDEOS = 2
IMAGE_HASH = re.compile(rb"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
QUOTED_MEDIA = {
    3: "[图片]", 34: "[语音]", 42: "[名片]", 43: "[视频]", 47: "[动画表情]",
    48: "[位置]", 50: "[通话]", 62: "[视频]",
}
QUOTED_MEDIA_XML = re.compile(r"<(?:videomsg|voicemsg|img|emoji|location)\b", re.IGNORECASE)
GROUP_RENAME = re.compile(
    r'(?:修改群名为|群名修改为|changed the group name to)\s*(?:“(.+)”|"(.+)")\s*\Z',
    re.IGNORECASE,
)


class MessageRow(NamedTuple):
    key: str
    chat: str
    sender: str | None
    created: int
    text: object
    mentions: tuple = ()
    server_id: int = 0
    reply_server_id: str = ""
    image: object = None
    quote_meta: tuple | None = None
    ref_image: object = None
    video: dict | Future | None = None
    finder_meta: tuple | None = None
    attachment: dict | None = None
    forward_videos: dict[int, str] | None = None
    forward_cards: dict[int, dict[str, str]] | None = None
    share_card: dict[str, str] | None = None
    ref_share_card: dict[str, str] | None = None
    forward_images: dict | None = None
    forward_details: dict | None = None


class Pat(NamedTuple):
    target: str
    text: str
    suffix: str


_PAT_TOKEN = re.compile(r'("?)\$\{([^}]+)\}\1')
_PAT_LINK = re.compile(r"</?_wc_custom_link_\b[^>]*>", re.IGNORECASE)


def _pat_field(node, name):
    field = node.find(name)
    return "".join(field.itertext()).strip() if field is not None else ""


def _pat_markup(text):
    return _PAT_LINK.sub("", html.unescape(text))


def room_fields(data):
    stream = BytesIO(data)
    def varint():
        value = 0
        for shift in range(0, 70, 7):
            byte = stream.read(1)[0]
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("invalid varint")
    while stream.tell() < len(data):
        tag = varint()
        wire = tag & 7
        size = varint() if wire in (0, 2) else {1: 8, 5: 4}[wire]
        if wire:
            if size > len(data) - stream.tell():
                raise ValueError("truncated field")
            value = stream.read(size)
            if wire == 2:
                yield tag, value


def location_text(candidates):
    for candidate in candidates:
        node = xml_node(candidate, "location")
        if node is None:
            continue
        name, address = (" ".join(node.get(key, "").split())[:180]
                         for key in ("poiname", "label"))
        placeholders = {"null", "(null)", "none", "undefined", "未知", "-", "0"}
        parts = [name] if name and name.casefold() not in placeholders else []
        if address and address.casefold() not in placeholders and address != name:
            parts.append(f"地址: {address}")
        try:
            lat, lon = float(node.get("x", "")), float(node.get("y", ""))
        except ValueError:
            pass
        else:
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                parts.append(f"坐标: 纬度{lat:.8g},经度{lon:.8g}")
        if parts:
            return "[位置分享: " + " | ".join(parts) + "]"
    return "[位置]"



def app_share_card(app, title, appinfo=None):
    for field in ("url", "dataurl"):
        url = (app.findtext(field) or "").strip()
        if len(url) > 8192 or any(char.isspace() for char in url):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            continue
        source = (app.findtext("sourcedisplayname") or "").strip()
        if not source and appinfo is not None:
            source = (appinfo.findtext("appname") or "").strip()
        title = title.strip() or "未命名"
        label = f"{source}｜{title}" if source and source != title else title
        description = " ".join((app.findtext("des") or "").split())[:300]
        return {"title": label[:300], "desc": description, "url": url}
    return None


def share(app, title, kind, appinfo=None, *, require_link=False):
    title = title.strip()
    if require_link and not title:
        return None
    card = app_share_card(app, title, appinfo)
    return render_share(title, kind, card) if card or not require_link else None


def render_share(title, kind, card):
    if card:
        return f"[分享: {card['title']}] {card['url']} {card['desc']}".rstrip()
    return f"[{'小程序' if kind in (33, 36) else '分享卡片'}：{title or '未命名'}]"


def file_label(title):
    title = title.strip()
    return f"[文件: {title}]" if valid_title(title) else "[文件]"


def record_items(app, limit_items):
    record = app.find("./recorditem/recordinfo")
    if record is None:
        record = xml_node(app.findtext("recorditem") or "", "recordinfo")
    if record is None:
        return []
    from itertools import islice
    return list(islice(record.iterfind("./datalist/dataitem"), max(0, min(MAX_RECORD_ITEMS, limit_items))))


def record_item_kind(item):
    try:
        return int(item.get("datatype") or item.findtext("datatype") or 0)
    except ValueError:
        return 0


def quoted_item(item):
    return (item.find("refermsg") is not None or item.find("appmsg/refermsg") is not None
            or item.find("revokemsg") is not None
            or any(tag in (item.findtext("datadesc") or "") for tag in ("<refermsg", "<revokemsg")))


def forward_details(items):
    """Keep the top-level media indices stable. Never trust copied quote text or paths."""
    from wx_history import clean
    items = items[:MAX_RECORD_ITEMS]
    budget = MAX_RECORD_ITEMS - len(items)
    deadline = time.monotonic() + 0.04
    result = {}
    remaining = 2000
    docs = 0

    def visit(item, depth, nested):
        nonlocal budget, remaining, docs
        if remaining <= 0 or time.monotonic() >= deadline:
            return []
        kind = record_item_kind(item)
        title = (item.findtext("datatitle") or "").strip()
        desc = (item.findtext("datadesc") or "").strip()
        lines = []
        if item.find("revokemsg") is not None or "<revokemsg" in desc:
            return []
        if quoted_item(item):
            title = "[引用消息]"
            kind = 0
        if nested:
            who = clean((item.findtext("sourcename") or "群友")[:80])[:24]
            label = {2: "[图片]", 3: "[语音]", 4: "[视频]", 8: "[文件]", 17: "[聊天记录]"}.get(kind, "")
            body = desc if kind == 1 and "<" not in desc else title
            lines.append(f"{'  ' * depth}{who}：{label}{clean(body[:512])[:240]}")
        if kind == 3:
            voice = item.find("voicetrans")
            transcript = ((voice.get("transtext") or voice.text) if voice is not None else None)
            transcript = transcript or item.findtext("transtext")
            duration = xml_int(item, "duration") or xml_int(item, "voicelength")
            if 0 < duration <= 600000:
                lines.append(f"{duration / 1000:g} 秒")
            if transcript:
                lines.append("转写：" + clean(transcript[:512])[:240])
        if kind == 8 and docs < 2:
            from wx_document import is_supported_document
            size = xml_int(item, "datasize")
            md5 = (item.findtext("fullmd5") or item.findtext("datamd5") or item.findtext("md5") or "").lower()
            if is_supported_document(title, size, md5):
                lines.append(("document", title, size, md5))
                docs += 1
        ref = item.find("refermsg")
        if ref is None:
            ref = item.find("appmsg/refermsg")
        if ref is None and "<refermsg" in desc and len(desc) <= 65536:
            app = xml_node(desc, "appmsg")
            if app is not None:
                ref = app.find("refermsg")
        if ref is not None and 0 < (server := xml_int(ref, "svrid")) <= 2**63 - 1:
            lines.append(("quote", str(server)))
        remaining -= sum(len(line) for line in lines if isinstance(line, str))
        if kind == 17 and depth < 3 and budget > 0 and remaining > 0:
            record = item.find("recordinfo")
            if record is None:
                record = item.find("recorditem/recordinfo")
            if record is None:
                record = item.find("recordxml/recordinfo")
            if record is None and item.find("datalist") is not None:
                record = item
            if record is None:
                raw = item.findtext("recordxml") or item.findtext("recorditem") or desc
                if len(raw) <= 131072:
                    record = xml_node(raw, "recordinfo")
            if record is not None:
                for child in record.iterfind("./datalist/dataitem"):
                    if budget <= 0 or remaining <= 0 or time.monotonic() >= deadline:
                        break
                    budget -= 1
                    lines.extend(visit(child, depth + 1, True))
        return lines

    for index, item in enumerate(items):
        if lines := visit(item, 1, False):
            result[index] = lines
    return result


def chat_record_cards(app, *, limit_items=MAX_RECORD_ITEMS):
    """Keep the share fields needed by the upstream media parser."""
    cards = {}
    for index, item in enumerate(record_items(app, limit_items)):
        if quoted_item(item) or record_item_kind(item) not in {5, 33, 36, 51}:
            continue
        card = {}
        for key, paths in {
            "title": ("datatitle", "weburlitem/title", "appmsg/title"),
            "desc": ("datadesc", "weburlitem/desc", "appmsg/des"),
            "url": ("weburlitem/link", "weburlitem/url", "appmsg/url", "link", "url", "dataurl"),
        }.items():
            value = next((text for path in paths if (text := (item.findtext(path) or "").strip())), "")
            if value and len(value) <= (8192 if key == "url" else 800):
                card[key] = value
        if card.get("url", "").startswith(("https://", "http://")):
            cards[index] = card
    return cards


def chat_record(app, title, limit_items=MAX_RECORD_ITEMS, limit_chars=2000):
    clean_title = " ".join((title or "").split())[:120] or "聊天记录"
    header = f"[合并转发：{clean_title}]"
    labels = {2: "[图片]", 3: "[语音]", 4: "[视频]", 5: "[链接]", 8: "[文件]", 17: "[聊天记录]"}
    lines = [header]
    items = record_items(app, limit_items)
    if not items:
        return header[:limit_chars]
    for item in items:
        who = " ".join((item.findtext("sourcename") or "").split()).replace("：", ":") or "群友"
        kind = record_item_kind(item)
        content = labels.get(kind)
        if quoted_item(item):
            content = "[引用消息]"
        elif content is None:
            content = " ".join((item.findtext("datadesc") or "").split())
            if kind != 1 and not content:
                content = "[消息]"
        elif kind in (5, 8, 17) and (item_title := " ".join((item.findtext("datatitle") or "").split())):
            content = f"{content} {item_title[:80]}"
        lines.append(f"{who}：{content}")
    result = "\n".join(lines)
    return result[:limit_chars - 1] + "…" if len(result) > limit_chars else result


def _forward_video_ref(item):
    # Forward hashes and timestamps do not identify a row in this chat.
    # The account-wide msg/video cache cannot attest ownership of a forward child.
    for field in ("dataurl", "streamweburl", "url"):
        value = (item.findtext(field) or "").strip()
        if len(value) > 2048 or any(char.isspace() for char in value):
            continue
        try:
            parsed = urlsplit(value)
        except ValueError:
            continue
        if (parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None
                and parsed.password is None and not parsed.fragment and parsed.path.lower().endswith(".mp4")):
            return value
    return None


def chat_record_video_refs(app, *, limit_items=MAX_RECORD_ITEMS):
    refs = {}
    for index, item in enumerate(record_items(app, limit_items)):
        if not quoted_item(item) and record_item_kind(item) == 4 and (locator := _forward_video_ref(item)):
            refs[index] = locator
            if len(refs) == MAX_FORWARD_VIDEOS:
                break
    return refs


def emoji_markup(text):
    return xml_node(re.sub(r"^[\w@-]+:\r?\n", "", text.strip()), "emoji")


def emoji_label(emoji):
    label = ""
    if emoji is not None:
        label = next((" ".join(value.split())[:100] for field in ("meaning", "caption")
                      if (value := emoji.get(field, "")).strip()), "")
    return f"[动画表情：{label}]" if label else "[动画表情]"


def quoted_app(ref, kind):
    raw = strip_sender_prefix((ref.findtext("content") or "").strip())
    inner = ref.find("content/msg/appmsg")
    if inner is None:
        inner = ref.find("content/appmsg")
    embedded = Payloads(raw)
    if inner is None and (kind == 49 or "<appmsg" in raw):
        inner = embedded.node("appmsg")
    return raw, inner, embedded


def quote(ref, question, display_name=None):
    if ref is None:
        return question, "", None, False, None, None
    packed_type = xml_int(ref, "type")
    kind, subtype = packed_type & 0xFFFFFFFF, packed_type >> 32
    sender = next((user for field in ("chatusr", "fromusr")
                   if (user := (ref.findtext(field) or "").strip()) and not user.endswith("@chatroom")), "")
    raw, inner, embedded = quoted_app(ref, kind)
    feed = inner.find("finderFeed") if inner is not None else None
    if feed is None:
        feed = ref.find("content/finderFeed")
    if feed is None:
        feed = ref.find("content/msg/finderFeed")
    if feed is None and "<finderFeed" in raw:
        feed = embedded.node("finderFeed")
    finder = finder_details(feed) if feed is not None else None
    ref_share_card = None
    if kind == 48:
        summary = location_text([raw])
    elif kind in QUOTED_MEDIA:
        summary = QUOTED_MEDIA[kind]
    elif finder is not None:
        summary = finder_card(finder)
    elif inner is not None:
        title = inner.findtext("title") or ""
        inner_kind = xml_int(inner, "type") or subtype
        if inner_kind == 6:
            summary = file_label(title)
        elif inner_kind == 19:
            summary = chat_record(inner, title, limit_items=20, limit_chars=1500)
        elif inner_kind == 51:
            summary = finder_card(None)
        else:
            appinfo = ref.find("content/msg/appinfo")
            if appinfo is None:
                appinfo = embedded.node("appinfo")
            ref_share_card = app_share_card(inner, title, appinfo)
            summary = render_share(title.strip(), inner_kind, ref_share_card)
    elif kind == 49 and subtype == 6:
        summary = file_label("")
    elif kind == 49 or "<appmsg" in raw:
        summary = "[分享卡片]"
    elif QUOTED_MEDIA_XML.search(raw) or kind != 1 and raw.startswith("<"):
        summary = "[媒体消息]"
    else:
        summary = " ".join(raw.split())[:200]
    raw_id = (ref.findtext("svrid") or "").strip()
    if raw_id.isascii() and raw_id.isdecimal() and len(raw_id) <= 19:
        server_id = int(raw_id)
        if 0 < server_id <= 0x7FFFFFFFFFFFFFFF:
            media_kind = kind if kind in (43, 47, 62) else kind == 3
            if finder is None and kind == 49 and (inner is None or subtype in (6, 51) or inner_kind in (6, 51)):
                media_kind = 49
            result = question, str(server_id), (sender, xml_int(ref, "createtime"), summary), media_kind
            return (*result, finder, ref_share_card)
    # No stable original ID: embedded quote XML can contain already recalled material.
    return question, "", None, False, None, None


def voice_text(parsed):
    for voice in parsed.nodes("voicetrans"):
        if transcript := " ".join((voice.get("transtext") or voice.text or "").split())[:500]:
            return f"[语音：{transcript}]"
    return "[语音消息]"


def image_candidates(row):
    created, body, compressed, packed = row
    hashes = [match.decode().lower() for match in IMAGE_HASH.findall(packed)] if isinstance(packed, bytes) else []
    parsed = body if isinstance(body, Payloads) else Payloads(body, compressed)
    for image in parsed.nodes("img"):
        if re.fullmatch(r"[0-9a-fA-F]{32}", md5 := image.get("md5", "")):
            hashes.append(md5.lower())
    return created, tuple(dict.fromkeys(hashes))


def is_recall(*payloads):
    for payload in payloads:
        if not (text := decode_text(payload)) or "<revokemsg" not in text:
            continue
        text = strip_sender_prefix(text.strip())
        node = xml_node(text, "sysmsg")
        if node is not None and node.get("type") == "revokemsg":
            revoke = node.find("revokemsg")
            if revoke is not None and revoke.find("content") is not None and revoke.find("newmsgid") is None:
                return True
    return False


def renamed_group_title(*payloads):
    for payload in payloads:
        text = decode_text(payload)
        if not text:
            continue
        text = strip_sender_prefix(text.strip())
        if text.startswith("<"):
            node = xml_node(text, "sysmsg")
            if node is None or node.get("type") != "sysmsgtemplate":
                continue
            content = node.find("sysmsgtemplate/content_template")
            if content is None:
                continue
            match = GROUP_RENAME.search(content.findtext("template") or "")
            if not match or (match[1] or match[2]) != "$remark$":
                continue
            title = content.findtext("link_list/link[@name='remark'][@type='link_plain']/plain")
        else:
            match = GROUP_RENAME.search(text)
            title = (match[1] or match[2]) if match else None
        if title and title.strip() and "\n" not in title and "\r" not in title:
            return title
    return None


def reference_row(db, table, server_id, is_image):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
        return None
    media = ""
    if is_image:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        packed = "m.packed_info_data" if "packed_info_data" in columns else "NULL"
        media = f", {packed}"
    rows = db.execute(f"""SELECT n.user_name, m.create_time, m.local_type, m.message_content, m.compress_content{media} FROM {table} m
        LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
        WHERE m.server_id=? ORDER BY m.local_id DESC""", (server_id,))
    found = None
    for row in rows:
        if row[2] == 10000 and is_recall(*row[3:5]):
            return RECALL
        if found is None:
            found = row if is_image else row[:2]
    return found


class Reader:
    def __init__(self, root, config, *, cursor_path=None):
        self.root, self.config = root, config
        self.names, self.members, self.owners, self.cards = {}, {}, {}, {}
        self.nicknames, self.remarks = {}, {}
        self._titles = None
        self.last_decrypt_at = None
        self.decrypt_stamps = {}
        self.rename_points = {}
        self.refresh_contacts = False
        self.media_private = None
        self.points, self.stamps = {}, {}
        self.shard_baselines = {}
        self.startup_shards = None
        self.rebased = set()
        self.awaiting_ids = set()
        self.sender_wait = {}
        self.sender_timeouts = 0
        self._old_recalls = OrderedDict()
        self.cursor_path = cursor_path
        if cursor_path is not None:
            try:
                stored = json.loads(cursor_path.read_text(encoding="utf-8"))
                self.points = {(shard, chat): (local, seq) for shard, chat, local, seq in stored
                               if isinstance(shard, str) and isinstance(chat, str)
                               and type(local) is int and type(seq) is int}
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError):
                logging.warning("微信读取游标暂不可用，从新快照建立基线")
        self.cursor_dirty = False
        self.warned = set()
        self._key_lock = Lock()
        self.keys, self.key_stamp = {}, None
        self.video_stop = Event()
        self.group_media_pool = ThreadPoolExecutor(max_workers=GROUP_MEDIA_WORKERS, thread_name_prefix="wx-media")
        self.group_media_jobs = {}
        self.group_media_pending = {}
        self.emoticon_retry = OrderedDict()
        self.group_media_deadline = 0.0

    def shards(self):
        try:
            with os.scandir(self.root / "message") as entries:
                return sorted(f"message/{e.name}" for e in entries if _SHARD.fullmatch(e.name) and e.is_file())
        except FileNotFoundError:
            return []

    def unique_title(self, group):
        if (titles := getattr(self, "_titles", None)) is not None:
            return titles.get(group)
        title = self.names.get(group)
        if not title or title in ("微信", "WeChat", "Weixin"):
            return None
        if any(peer != group and title in (name, self.nicknames.get(peer))
               for peer, name in self.names.items()):
            return None
        return title

    def display_name(self, user, chat=None):
        group = bool(chat and chat.endswith("@chatroom"))
        preferred = self.cards.get((chat, user)) if group else self.remarks.get(user)
        for name in (preferred, self.nicknames.get(user)):
            name = (name or "").strip()
            if name and name != user and not name.casefold().startswith("wxid_"):
                return name
        return "群友" if group else "好友"

    def contacts(self, db):
        rows = db.execute("SELECT username, remark, nick_name FROM contact").fetchall()
        names = {user: remark or nick for user, remark, nick in rows if remark or nick}
        members = defaultdict(list)
        for group, user in db.execute("""SELECT room.username, member.username FROM chatroom_member m
                JOIN chat_room room ON room.id=m.room_id JOIN contact member ON member.id=m.member_id"""):
            members[group].append(user)
        owners, cards = {}, {}
        ext = "ext_buffer" if any(row[1] == "ext_buffer" for row in db.execute("PRAGMA table_info(chat_room)")) else "NULL"
        for group, owner, data in db.execute(f"SELECT username,owner,{ext} FROM chat_room"):
            if owner:
                owners[group] = owner
                if owner not in members[group]:
                    members[group].append(owner)
            if not isinstance(data, bytes):
                continue
            try:
                for tag, member in room_fields(data):
                    if tag != 10:
                        continue
                    try:
                        fields = dict(room_fields(member))
                        user = fields.get(10, b"").decode()
                        card = fields.get(18, b"").decode().strip()
                    except (ValueError, IndexError, KeyError):
                        continue
                    if user and card:
                        cards[group, user] = card
            except (ValueError, IndexError, KeyError):
                pass
        self.members, self.owners, self.cards = members, owners, cards
        self.nicknames = {user: nick for user, _, nick in rows if nick}
        self.remarks = {user: remark for user, remark, _ in rows if remark}
        # Build once per contact snapshot. Every typed character rechecks this title.
        counts = Counter(label for peer, name in names.items() for label in {name, self.nicknames.get(peer)} if label)
        self._titles = {peer: name for peer, name in names.items()
                        if counts[name] == 1 and name not in ("微信", "WeChat", "Weixin")}
        self.names = names

    def refresh_keys(self):
        with self._key_lock:
            try:
                stamp = fingerprint(STATE / "account-keys.dpapi")
                if stamp != self.key_stamp:
                    keys = read_keys() if stamp is not None else {}
                    clear_snapshots(self.root)
                    self.stamps.clear()
                    self.keys, self.key_stamp = keys, stamp
            except (OSError, ValueError, RuntimeError, KeyError):
                self.keys, self.key_stamp = {}, None
                clear_snapshots(self.root)
                raise
            return self.keys

    def poll(self, contacts_only=False):
        try:
            self.refresh_keys()
            self.warned.discard(("keys",))
        except (OSError, ValueError, RuntimeError, KeyError):
            if ("keys",) not in self.warned:
                self.warned.add(("keys",))
                logging.warning("数据库密钥暂不可用，稍后再读")
        events, points, stamps = [], {}, {}
        self.group_media_deadline = 0.0
        names = (CONTACT,)
        db_readable = True
        if not contacts_only:
            try:
                shards = tuple(self.shards())
                missing = sum(name not in self.keys for name in shards)
                interrupted = bool(missing or not shards or ("keys",) in self.warned)
                if self.startup_shards is None:
                    self.startup_shards = set(shards)
                names += shards
                self.warned.discard(("message",))
            except OSError as exc:
                missing, interrupted = getattr(self, "missing_key_count", 0), True
                if ("message",) not in self.warned:
                    self.warned.add(("message",))
                    logging.warning("微信消息目录暂不可用，下轮再读 (%s)", type(exc).__name__)
        for name in names:
            try:
                stamp = fingerprint(self.root / name), fingerprint(self.root / (name + "-wal"))
                if not stamp[0]:
                    db_readable = False
                    continue
                if stamp == self.stamps.get(name):
                    continue
                for attempt in range(2):
                    try:
                        with snapshot(self.root, name, self.keys, stamp) as db:
                            if self.decrypt_stamps.get(name) != stamp:
                                self.last_decrypt_at = time.time()
                                self.decrypt_stamps[name] = stamp
                            if name == CONTACT:
                                self.contacts(db)
                            else:
                                rows, next_points, pending_media = self.messages(db, name, file_id=stamp[0][2:])
                        break
                    except (PermissionError, sqlite3.OperationalError):
                        if attempt:
                            raise
                        time.sleep(0.05)
                self.warned = {warning for warning in self.warned if warning[0] != name}
                if name == CONTACT:
                    self.stamps[name] = stamp
                else:
                    events.extend(rows)
                    points.update(next_points)
                    if not pending_media:
                        stamps[name] = stamp
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                db_readable = False
                if name != CONTACT:
                    interrupted = True
                error_type = type(exc).__name__
                if isinstance(exc, SnapshotError):
                    error_type = "snapshot_validation_failed"
                elif isinstance(exc, ValueError):
                    error_type = "snapshot_changed" if exc.args == ("snapshot_changed",) else "invalid_snapshot_value"
                warning = name, error_type
                if warning not in self.warned:
                    logging.warning("%s 快照暂不可用，下轮再读 (%s)", *warning)
                    self.warned.add(warning)

        if not contacts_only:
            self.missing_key_count, self.receive_interrupted = missing, interrupted
            self.db_readable = db_readable and not interrupted and CONTACT in self.keys
        if not contacts_only and self.refresh_contacts:
            self.refresh_contacts = False
            self.stamps.pop(CONTACT, None)
            self.poll(contacts_only=True)

        delivered_media = []
        if not contacts_only:
            now = time.monotonic()
            for location, (since, _) in tuple(self.sender_wait.items()):
                if now - since > 300:
                    del self.sender_wait[location]
            blocked = set()
            for key, (expiry, event, base, image, quote_meta, ref_image) in self.group_media_pending.items():
                if event.chat in blocked:
                    continue
                if now < expiry and any(isinstance(job, Future) and not job.done() for job in (image, ref_image, event.video)):
                    blocked.add(event.chat)
                    continue
                events.append(self.media_event(event, base, image, quote_meta, ref_image))
                delivered_media.append(key)

        def commit():
            if points and not points.items() <= self.points.items():
                self.points.update(points)
                self.cursor_dirty = True
            self.stamps.update(stamps)
            for location in tuple(self.sender_wait):
                if location[:2] in points and points[location[:2]] >= location[2:]:
                    del self.sender_wait[location]
            self.awaiting_ids.difference_update(row.key.rsplit(":", 1)[0] for row in events if row.text is SERVER_ID)
            for key in delivered_media:
                self.group_media_pending.pop(key, None)
            if self.cursor_dirty and self.cursor_path is not None and not self.group_media_pending:
                try:
                    atomic_write(self.cursor_path, json.dumps(
                        [(*key, *point) for key, point in self.points.items()]
                    ).encode("utf-8"))
                except OSError:
                    logging.warning("微信读取游标暂未保存，下轮重试")
                else:
                    self.cursor_dirty = False


        return sorted(events, key=lambda row: row.created), commit

    @staticmethod
    def _tail(db, table):
        return db.execute(f"""SELECT local_id,COALESCE(sort_seq,0) FROM {table}
            ORDER BY local_id DESC,COALESCE(sort_seq,0) DESC LIMIT 1""").fetchone() or (0, 0)

    def messages(self, db, shard, *, file_id=None):
        events, points = [], {}
        pending_media = False
        waiting = set()
        now = time.time()
        groups = self.config["allowed_groups"]
        peers = dict.fromkeys((*groups, *self.config.get("owner_wxids", {}),
                              *self.config.get("allowed_private_wxids", ()), *self.names))
        peers.update(dict.fromkeys(row[0] for row in db.execute("SELECT user_name FROM Name2Id")))
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'Msg_*'")}
        known = self.shard_baselines.get(shard)
        first_scan = known is None or known[0] != file_id
        if first_scan:
            # Capture tails in this snapshot, even when Name2Id cannot yet resolve a peer.
            saved = {message_table(peer): (db_name, peer)
                     for db_name, peer in self.points if db_name == shard}
            if known is not None:
                # Keep comparable cursor positions, but no local row identity survives
                # replacement of the file, even when the new tail is further ahead.
                previous = set(saved.values())
                previous.update((shard, peer) for peer in peers if peer and message_table(peer) in tables)
                self._discard_locations(shard, previous)
            tails = {table: self._tail(db, table) for table in tables if _TABLE.fullmatch(table)}
            new_shard = known is None and self.startup_shards is not None and shard not in self.startup_shards
            historical = {table: tail for table, tail in tails.items()
                          if (table not in saved and not new_shard)
                          or (table in saved and tail < self.points[saved[table]])}
            stale = {key for table, key in saved.items() if table not in tables or table in historical}
        else:
            historical = known[1]
            stale = set()
        for group in peers:
            if not group or group == self.config["bot_wxid"]:
                continue
            private = group not in groups
            if private and group.endswith("@chatroom"):
                continue
            table = message_table(group)
            key = shard, group
            if table not in tables:
                if key in self.points:
                    stale.add(key)
                    historical.pop(table, None)
                continue
            baseline = first_scan and table in historical
            previous = historical[table] if baseline else self.points.get(key, historical.get(table, (0, 0)))
            points[key] = previous
            allow_media = not private or self.media_private is None or group in self.media_private
            if allow_media:
                recalled = set()
                recalled_servers = set()
                for local, server, created, body, compressed in db.execute(f"""SELECT local_id,server_id,create_time,
                    message_content,compress_content FROM {table}
                    WHERE local_type=10000 AND sort_seq>=? AND create_time>=?""",
                    (int(now - RECALL_WINDOW) * 1000, now - RECALL_WINDOW)):
                    if is_recall(body, compressed):
                        row_key = f"{group}:{shard}:{local}"
                        recalled.add(row_key)
                        if server and server > 0:
                            recalled_servers.add(str(server))
                        events.append(MessageRow(row_key, group, None, created, RECALL, server_id=server))
                if recalled:
                    for pending_key, (expiry, event, *media) in list(self.group_media_pending.items()):
                        if event.chat != group:
                            continue
                        if event.key.rsplit(":", 1)[0] in recalled or str(event.server_id) in recalled_servers:
                            del self.group_media_pending[pending_key]
                        elif event.video is not None and str(event.reply_server_id) in recalled_servers:
                            self.group_media_pending[pending_key] = expiry, event._replace(video=None), *media
            if baseline:
                continue
            tail = tails[table] if first_scan else self._tail(db, table)
            if tail <= previous:
                if tail[0] < previous[0]:
                    stale.add(key)
                    historical[table] = points[key] = tail
                continue
            cursor = previous
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            packed_col = "m.packed_info_data" if "packed_info_data" in columns else "NULL"
            for row in db.execute(f"""SELECT m.local_id,m.sort_seq,m.server_id,m.local_type,m.create_time,
                    n.user_name,m.message_content,m.compress_content,m.source,{packed_col} FROM {table} m
                    LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
                    WHERE (m.local_id,COALESCE(m.sort_seq,0))>(?,?)
                    ORDER BY m.local_id,COALESCE(m.sort_seq,0)""",
                    previous):
                incoming = self._read_message(db, shard, group, row, private, allow_media, now)
                location = shard, group, row[0], row[1] or 0
                if location in self.sender_wait:
                    waiting.add(location)
                if incoming is None:
                    pending_media = True
                    break
                events.extend(incoming)
                cursor = row[0], row[1] or 0
            points[key] = cursor
        if first_scan:
            self.shard_baselines[shard] = (file_id, historical)
        # A removed or truncated table cannot own a cursor beyond its new tail.
        if stale:
            self._discard_locations(shard, stale)
            self.points = {key: point for key, point in self.points.items() if key not in stale}
            self.cursor_dirty = True
        # Retain timed-out positions until commit so a failed report can replay.
        for location in tuple(self.sender_wait):
            if location[0] == shard and location not in waiting:
                del self.sender_wait[location]
        self._bind_late_ids(db, shard, tables, events)
        return events, points, pending_media

    def _discard_locations(self, shard, tables):
        self.rebased.update(tables)
        for location in tuple(self.sender_wait):
            if location[:2] in tables:
                del self.sender_wait[location]
        prefixes = tuple(f"{chat}:{shard}:" for _, chat in tables)
        self.awaiting_ids = {key for key in self.awaiting_ids if not key.startswith(prefixes)}
        for key, (_, event, *_) in list(self.group_media_pending.items()):
            if event.key.startswith(prefixes):
                del self.group_media_pending[key]
        for key in tuple(self.group_media_jobs):
            if key[0] == "image" and (shard, key[1]) in tables and key[2].startswith(shard + ":"):
                self.group_media_jobs.pop(key).cancel()

    def _bind_late_ids(self, db, shard, tables, events):
        # WeChat can fill in server_id without advancing either cursor column.
        # Check both delivered messages and media still waiting for a decoder.
        pending = {row.key.rsplit(":", 1)[0]: key for key, (_, row, *_) in self.group_media_pending.items()
                   if not row.server_id or row.server_id < 0}
        for key in self.awaiting_ids | pending.keys():
            group, name, local = key.rsplit(":", 2)
            if shard != name or (table := message_table(group)) not in tables:
                continue
            found = db.execute(f"SELECT server_id,create_time FROM {table} WHERE local_id=? AND server_id>0",
                               (int(local),)).fetchone()
            if not found:
                continue
            if key in pending:
                token = pending[key]
                expiry, event, *media = self.group_media_pending[token]
                attachment = event.attachment
                if attachment and attachment["type"] == "voice":
                    attachment = dict(attachment, server=found[0])
                self.group_media_pending[token] = expiry, event._replace(server_id=found[0], attachment=attachment), *media
            if key in self.awaiting_ids:
                events.append(MessageRow(key + ":0", group, None, found[1], SERVER_ID, server_id=found[0]))

    def _read_message(self, db, shard, group, row, private, allow_media, now):
        """Return events for one row, or None to retry from this chat's cursor."""
        local, seq, server, kind, created, sender, body, compressed, source, packed = row
        if not private and kind == 10000:
            order = created, seq or 0
            if order > self.rename_points.get(group, (0, 0)):
                title = renamed_group_title(body, compressed)
                if title:
                    self.rename_points[group] = order
                    # A delayed system message must not replace a newer contact title.
                    self.refresh_contacts |= title != self.nicknames.get(group)
            return ()
        if not isinstance(kind, int):
            return ()
        base, sub = kind & 0xFFFFFFFF, (kind >> 32) & 0xFFFFFFFF
        if base not in (1, 3, 34, 43, 47, 48, 49):
            return ()
        event_key = f"{group}:{shard}:{local}:{seq}"
        source_key = f"{group}:{server}" if server and server > 0 else event_key
        parsed = Payloads(body, compressed, sender=sender)
        if base == 49 and (pats := self.pats(group, sub, parsed=parsed)) is not None:
            pat_key = source_key if private else event_key
            return tuple(MessageRow(f"{pat_key}:pat:{index}", group, actor, created, pat, server_id=server)
                         for index, actor, pat in pats)
        # Returning None leaves this chat's cursor and the shard stamp retryable.
        location = shard, group, local, seq or 0
        if not sender:
            tick = time.monotonic()
            if location not in self.sender_wait and len(self.sender_wait) >= 4096:
                # Leave the cursor retryable until a slot is released on commit.
                return None
            since, warned = self.sender_wait.setdefault(location, (tick, False))
            if tick - since < 10:
                return None
            if not warned:  # A failed report can replay this same row.
                self.sender_wait[location] = (since, True)
                self.sender_timeouts += 1
                logging.warning("发送者映射等待超时，已跳过 1 条，累计 %d 条", self.sender_timeouts)
            return ()
        self.sender_wait.pop(location, None)
        if sender == self.config["bot_wxid"] or private and sender != group:
            return ()
        result = self.trigger(sender, body, source, base, sub, compressed, group=group,
                              packed=packed if allow_media else None,
                              created=created if allow_media else None, include_finder=allow_media,
                              include_forward_video=allow_media, parsed=parsed)
        if result is None or source_key in self.group_media_pending:
            return ()
        text, mentions, reply_id = result[:3]
        table = message_table(group)
        attachment = None
        if allow_media and base == 34 and text == "[语音消息]":
            if not (server and server > 0) and -2 <= now - created < 10:
                return None
            # Keep a locator for late binding even after the short transcription wait.
            attachment = {"type": "voice", "server": max(0, server or 0)}
        if allow_media and base == 49:
            attachment = document_metadata(sender, created, sub, parsed=parsed)
        quote_meta, ref_media = None, False
        video = result[3] if base == 43 else None
        finder, ref_finder = result[5:7] if len(result) > 5 else (None, None)
        forward_videos = result[7] if len(result) > 7 else None
        forward_cards = None
        forward_items = []
        details = None
        share_card = None
        ref_share_card = result[8] if allow_media and len(result) > 8 else None
        if allow_media and base == 49 and (app := parsed.node("appmsg")) is not None:
            if text.startswith("[合并转发："):
                count = len(text.splitlines()) - 1
                forward_cards = chat_record_cards(app, limit_items=count)
                items = record_items(app, count)
                details = forward_details(items)
                forward_items = [(index, item) for index, item in enumerate(items) if record_item_kind(item) == 2 and not quoted_item(item)]
            elif not reply_id and text.startswith("[分享: "):
                share_card = app_share_card(app, app.findtext("title") or "", parsed.node("appinfo"))
        picture = (created, parsed, None, packed) if base == 3 and allow_media else None
        emoji = parsed.node("emoji") if base == 47 and allow_media else None
        ref_emoji = None
        image_file = attachment if attachment and attachment["type"] == "document" else None
        if base == 49 and allow_media and reply_id:
            for app in parsed.nodes("appmsg"):
                ref = app.find("refermsg")
                if ref is not None and (xml_int(ref, "type") & 0xFFFFFFFF) == 47 and (sub == 57 or xml_int(app, "type") == 57):
                    ref_emoji = ref.find("content/msg/emoji")
                    if ref_emoji is None:
                        ref_emoji = emoji_markup(ref.findtext("content") or "")
                    break
        if reply_id:
            quote_meta, ref_media = result[3:5]
            target = int(reply_id)
            try:
                ref = reference_row(db, table, target, ref_media and allow_media)
                if ref is not RECALL:
                    ref = self.other_shard_reference(shard, table, target, ref_media and allow_media, ref)
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                # An unavailable snapshot cannot prove a withdrawal or vouch for the quote.
                return (MessageRow(event_key, group, sender, created, text, mentions, server),)
            if ref is RECALL:
                # Invalidate older cached media before publishing this question.
                return (MessageRow(f"{group}:{target}", group, None, created, RECALL, server_id=target),
                        MessageRow(event_key, group, sender, created, text, mentions, server, reply_id))
            if ref:
                ref_sender, ref_created, *media = ref
                xml_sender, xml_created, summary = quote_meta
                quote_meta = ref_sender or xml_sender, ref_created or xml_created, summary
                if media and isinstance(media[0], int):
                    ref_type = media[0] & 0xFFFFFFFF
                    if ref_type == 3 and ref_media is True:
                        picture = (ref_created, Payloads(*media[1:3]), None, media[3])
                    elif ref_type == 47 and ref_media == 47:
                        stored_emoji = self.find_emoji(*media[1:3])
                        if stored_emoji is not None:
                            ref_emoji = stored_emoji
                            quote_meta = (*quote_meta[:2], emoji_label(ref_emoji))
                    elif ref_type == 43 and ref_media in (43, 62):
                        ref_video = self.trigger(ref_sender or xml_sender, media[1], None, 43,
                                                 compressed=media[2], packed=media[3],
                                                 created=ref_created or xml_created)
                        quote_meta = (*quote_meta[:2], ref_video[0], ref_video[3])
                    elif ref_type == 49 and ref_media == 49:
                        # Only trust attachment metadata from this chat's original database row.
                        image_file = document_metadata(ref_sender, ref_created, media[0] >> 32, *media[1:3])
                        stored = self.trigger(ref_sender or xml_sender, media[1], None, 49,
                                              media[0] >> 32, media[2], include_finder=True)
                        if stored and len(stored) > 5 and stored[5] is not None:
                            ref_finder = stored[5]
                            quote_meta = (*quote_meta[:2], stored[0])
        image = None
        media_started = time.monotonic()
        if picture:
            key = ("image", group, reply_id or str(server or f"{shard}:{local}"))
            image = self.group_media(key, self.cached_group_image, table[4:], picture,
                                     private_age=now - created if private else None)
            if private and image is None and -2 <= now - created < 10:
                # The database can publish the row before filling its attachment hash.
                self.group_media_jobs.pop(key, None)
                return None
        if (image_file and image_file["title"].lower().endswith(".mp4") and image_file["md5"]
                and 16 <= image_file["size"] <= MAX_MP4_FILE_BYTES):
            # Use the original server ID for both inbound and quoted rows.
            token = str(reply_id or server) if reply_id or server and server > 0 else event_key
            video = self.group_media(("mp4", group, token, image_file["md5"]),
                                     cache_pending_mp4, self.root.parent, image_file, stop=self.video_stop,
                                     deadline=media_started + 640)
        if image_file and image_file["title"].lower().endswith(IMAGE_SUFFIXES):
            image = self.group_media(("file", group, reply_id or source_key), cache_image_file,
                                     self.root.parent, image_file)
        native = video if base == 43 else quote_meta[3] if quote_meta and len(quote_meta) > 3 else None
        if isinstance(native, dict) and native.get("paths"):
            original_time = (created if base == 43 else quote_meta[1]) if native.get("size", 0) > MAX_MP4_BYTES else 0
            video = self.group_media(("native_mp4", native["paths"][0]), cache_pending_mp4, self.root.parent,
                                     native, native_created=original_time, stop=self.video_stop,
                                     deadline=media_started + 640)
        expiry = media_started + (45 if isinstance(video, Future) else 10 if private else 20)
        partial = {} if forward_items else None
        if forward_items:
            image = self.group_media(("record", group, source_key), self.forward_images,
                                     table[4:], created, forward_items, deadline=expiry - 0.25, images=partial)
        rescue = private and -2 <= now - created < 10
        rescue_until = media_started + min(10, 10 - (now - created)) if rescue else None
        if emoji is not None:
            image = self.cached_emoticon(emoji, group=not private, rescue_until=rescue_until)
        ref_image = (self.cached_emoticon(ref_emoji, group=not private, rescue_until=rescue_until)
                     if ref_emoji is not None else None)
        wants_image = allow_media and ref_media is True and picture is None
        wants_emoji = allow_media and (private and base == 47 or ref_media == 47 or ref_emoji is not None)
        if rescue and image is None and (
            wants_image or wants_emoji and ref_image is None
        ):
            return None
        event = MessageRow(event_key, group, sender, created, text, mentions, server, reply_id,
                           video=video, finder_meta=(finder, ref_finder) if finder or ref_finder else None,
                           attachment=attachment, forward_videos=forward_videos, forward_cards=forward_cards,
                           share_card=share_card, ref_share_card=ref_share_card,
                           forward_images=partial, forward_details=details)
        # Reuse the ordered pending buffer so later questions cannot overtake their image.
        waiting = any(row.chat == group for _, row, *_ in self.group_media_pending.values())
        if waiting or any(isinstance(job, Future) for job in (image, ref_image, event.video)):
            if len(self.group_media_pending) >= 128:
                return None
            self.group_media_pending[source_key] = expiry, event, base, image, quote_meta, ref_image
            return ()
        return (self.media_event(event, base, image, quote_meta, ref_image),)

    def media_event(self, event, base, image, quote_meta, ref_image):
        if event.video is not None and base in (43, 49):
            clip = (event.video if isinstance(event.video, Future) and not event.video.done()
                    else self.ready_media(event.video))
            if event.reply_server_id and quote_meta:
                if clip:
                    quote_meta = (*quote_meta[:3], clip)
                clip = None
            event = event._replace(video=clip)
        if image is None and quote_meta is None and ref_image is None:
            return event
        image, ref_image = self.ready_media(image), self.ready_media(ref_image)
        if image is WXGF_UNAVAILABLE:
            image = None
        if event.forward_images is not None:
            return event._replace(forward_images=image or event.forward_images.copy())
        if image is not None and not event.reply_server_id and (base in (3, 47) or event.attachment):
            return event._replace(text="", image=image, attachment=None)
        if image is not None and event.reply_server_id and quote_meta and quote_meta[2].startswith("[文件"):
            quote_meta = (*quote_meta[:2], "[图片]")
        return event._replace(image=image, quote_meta=quote_meta, ref_image=ref_image)

    def pats(self, chat, sub, *payloads, parsed=None):
        """Return all pats in a message row, or None for an ordinary app message."""
        if sub not in (0, 62):
            return None
        parsed = parsed if parsed is not None else Payloads(*payloads)
        for app in parsed.nodes("appmsg"):
            if (xml_int(app, "type") or sub) != 62:
                continue
            info = app.find("patinfo")
            if info is None:
                continue
            pats = []
            for index, node in enumerate(info.findall("records/record") or [info]):
                def field(name):
                    return _pat_field(node, name) or _pat_field(info, name)

                actor = field("fromusername")
                target = field("pattedusername")
                if not actor or actor == self.config["bot_wxid"] or not target:
                    continue
                if field("chatusername") != chat or chat not in self.config["allowed_groups"] and actor != chat:
                    continue

                def name(wxid):
                    return self.display_name(wxid, chat)

                def render(value):
                    return " ".join(_PAT_TOKEN.sub(lambda match: name(match[2]), value).split())

                template = _pat_markup(field("template"))
                suffix = _pat_markup(field("patsuffix"))
                tail = ""
                for match in reversed(list(_PAT_TOKEN.finditer(template))):
                    if match[2] == target:
                        tail = template[match.end():].strip()
                        break
                if template:
                    text = render(template)
                    if suffix and not tail:
                        text += render(suffix)
                else:
                    text = f"{name(actor)} 拍了拍 {name(target)}{render(suffix)}"
                pats.append((index, actor, Pat(target, text[:500], render(suffix or tail)[:160])))
            return pats
        return [] if sub == 62 else None

    def other_shard_reference(self, shard, table, server_id, is_image, found=None):
        for name in self.shards():
            if name == shard:
                continue
            if name not in self.keys:
                raise KeyError("missing shard key")
            for attempt in range(2):
                try:
                    found = self._shard_reference(name, table, server_id, is_image, found)
                    if found is RECALL:
                        return RECALL
                    break
                except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                    if attempt or isinstance(exc, KeyError):
                        raise
                    time.sleep(0.05)
        return found

    def _shard_reference(self, name, table, server_id, is_image, found):
        stamp = fingerprint(self.root / name), fingerprint(self.root / (name + "-wal"))
        # A withdrawal on another shard wins even after a restart. Cache only
        # its IDs here, never quoted bodies.
        key = name, table
        cached = self._old_recalls.get(key)
        if found and cached and cached[0] == stamp:
            if server_id in cached[1]:
                return RECALL
            return found
        with snapshot(self.root, name, self.keys, stamp) as db:
            if not found:
                found = reference_row(db, table, server_id, is_image)
                if found is RECALL:
                    return RECALL
                return found
            withdrawn = set()
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone():
                for number, body, compressed in db.execute(f"""SELECT server_id,message_content,compress_content
                        FROM {table} WHERE local_type=10000 AND server_id>0"""):
                    if is_recall(body, compressed):
                        withdrawn.add(number)
                    if len(withdrawn) > 4096:
                        break
            if len(withdrawn) > 4096:
                if reference_row(db, table, server_id, False) is RECALL:
                    return RECALL
                return found
            self._old_recalls[key] = stamp, withdrawn
            if len(self._old_recalls) > 64:
                self._old_recalls.popitem(last=False)
            if server_id in withdrawn:
                return RECALL
        return found

    @staticmethod
    def find_emoji(*payloads):
        for payload in payloads:
            if decoded := decode_text(payload):
                emoji = emoji_markup(decoded)
                if emoji is not None:
                    return emoji
        return None

    def group_media(self, key, load, *args, **kwargs):
        if not self.group_media_deadline:
            self.group_media_deadline = time.monotonic() + GROUP_MEDIA_WAIT
        job = self.group_media_jobs.get(key)
        if job is not None and job.done() and key[0] != "emoticon":
            self.group_media_jobs.pop(key)
            job = None
        if job is None:
            for done_key, done_job in list(self.group_media_jobs.items()):
                if done_job.done():
                    del self.group_media_jobs[done_key]
            if len(self.group_media_jobs) >= GROUP_MEDIA_QUEUE:
                return None
            job = self.group_media_pool.submit(load, *args, **kwargs)
            self.group_media_jobs[key] = job
        try:
            return job.result(timeout=max(0.0, self.group_media_deadline - time.monotonic()))
        except MediaTimeout:
            return job
        except Exception:
            return self.ready_media(job)

    @staticmethod
    def ready_media(value):
        if not isinstance(value, Future):
            return value
        if value.done():
            try:
                return value.result()
            except Exception:
                logging.info("群媒体读取失败")
        return None

    def cached_emoticon(self, emoji, *, group=False, rescue_until=None):
        digest = emoji.get("md5", "").lower()
        if not re.fullmatch(r"[0-9a-f]{32}", digest):
            return None
        args = self.root.parent, digest, emoji.get("aeskey", ""), emoji.get("len", "")
        if hit := cached_emoticon_path(digest):
            return hit
        key = "emoticon", digest
        now = time.monotonic()
        job = self.group_media_jobs.get(key)
        if rescue_until is not None:
            self.emoticon_retry.pop(digest, None)
        if job is not None and job.done() and self.emoticon_retry.get(digest, 0) <= now:
            del self.group_media_jobs[key]
            job = None
        if job is None and self.emoticon_retry.get(digest, 0) > now:
            return None
        urls = tuple(emoji.get(name, "") for name in ("thumburl", "cdnurl", "encrypturl"))
        if rescue_until is not None:
            # A slow CDN miss can finish after polling has queued the row.
            def load():
                for _ in range(24):
                    path = cache_emoticon(*args, urls=urls, load_db=self.emoticon_metadata)
                    remaining = rescue_until - time.monotonic()
                    if path or remaining <= 0:
                        return path
                    time.sleep(min(0.45, remaining))
            return self.group_media(key, load)
        result = self.group_media(key, cache_emoticon, *args, urls=urls, load_db=self.emoticon_metadata)
        if job is None and key in self.group_media_jobs:
            self.emoticon_retry[digest] = now + 60
            self.emoticon_retry.move_to_end(digest)
            if len(self.emoticon_retry) > 3000:
                self.emoticon_retry.popitem(last=False)
        return result

    def emoticon_metadata(self, digest):
        key = self.keys.get(EMOTICON_DB) or media_keys().get("emoticon_key")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", key):
            return (None,)
        try:
            main = self.root / EMOTICON_DB
            stamp = fingerprint(main), fingerprint(main.with_suffix(".db-wal"))
            with snapshot(self.root, EMOTICON_DB, {EMOTICON_DB: key}, stamp) as db:
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                for table in ("kNonStoreEmoticonTable", "Emoticon"):
                    if table not in names:
                        continue
                    columns = {row[1].lower() for row in db.execute(f'PRAGMA table_info("{table}")')}
                    if "md5" not in columns:
                        continue
                    fields = [f'"{name}"' if name in columns else "NULL"
                              for name in ("encrypt_key", "thumb_url", "cdn_url")]
                    row = db.execute(f'SELECT {",".join(fields)} FROM "{table}" WHERE md5=? LIMIT 1', (digest,)).fetchone()
                    if row and any(row):
                        secret, thumb, cdn = row
                        if isinstance(secret, bytes) and len(secret) == 32:
                            secret = secret.decode("ascii", errors="ignore")
                        return (secret, *(url for url in (thumb, cdn) if isinstance(url, str)))
        except (OSError, ValueError, sqlite3.Error):
            pass
        return (None,)

    def forward_images(self, digest, created, items, *, deadline=float("inf"), images=None):
        # Never follow forwarded paths or search another chat's attachment directory.
        images, keys = {} if images is None else images, media_keys()
        for index, item in items:
            hashes = []
            for field in ("fullmd5", "md5", "datamd5", "dataid", "thumbfullmd5", "thumbmd5"):
                value = (item.findtext(field) or item.get(field) or "").strip().lower()
                if re.fullmatch("[0-9a-f]{32}", value) and value not in hashes:
                    hashes.append(value)
            if not hashes:
                continue
            source_time = xml_int(item, "srcMsgCreateTime") or xml_int(item, "srcmsgcreatetime")
            for stamp in dict.fromkeys((created, xml_int(item, "sourcetime") or created, source_time or created)):
                if time.monotonic() >= deadline:
                    return images
                path = cache_image(self.root.parent, digest, hashes, stamp, keys, verify=True, deadline=deadline)
                if path and path is not WXGF_UNAVAILABLE:
                    images[index] = path
                    break
        return images

    def cached_group_image(self, digest, row, *, private_age=None):
        # Retry in a worker so a slow decode never stalls the reader for other chats.
        created, hashes = image_candidates(row)
        if not hashes:
            return None
        wait = 4.5 if private_age is None else max(0, min(10, 10 - private_age))
        deadline = time.monotonic() + wait
        while True:
            remaining = deadline - time.monotonic()
            allow_thumb = remaining <= (0 if private_age is None else 2)
            path = cache_image(self.root.parent, digest, hashes, created, media_keys(), allow_thumb=allow_thumb)
            if path is WXGF_UNAVAILABLE:
                return WXGF_UNAVAILABLE if private_age is not None else None
            if path or remaining <= 0:
                return path
            time.sleep(min(0.45, remaining))

    def strip_mentions(self, text, group, mentions):
        names = set()
        for user in mentions:
            if user == "notify@all":
                names.update(("所有人", "全体成员"))
            else:
                names.update(filter(None, (self.cards.get((group, user)), self.nicknames.get(user),
                                           self.remarks.get(user), user)))
                if user == self.config["bot_wxid"] and self.config.get("bot_nickname"):
                    names.add(self.config["bot_nickname"])
        if not names:
            return text
        names_pattern = "|".join(re.escape(name) for name in sorted(names, key=lambda n: (-len(n), n)))
        pattern = rf"(?:[ \t\u2005]*@(?:{names_pattern})(?=\s|$))+[ \t\u2005]*"

        def spacing(match):
            matched = match.group()
            return " " if matched[0].isspace() or matched[-1].isspace() else ""

        return re.sub(pattern, spacing, text).lstrip()

    def trigger(self, sender, body, source, base=1, sub=0, compressed=None, *, group=None,
                packed=None, created=None, include_finder=False, include_forward_video=False, parsed=None):
        parsed = parsed if parsed is not None else Payloads(body, compressed, sender=sender)
        candidates = parsed.texts
        if not candidates and base not in (1, 3, 34, 43, 47, 48) and (base, sub) != (49, 6):
            return None
        mentions = parse_source_mentions(source) or ()
        if base == 3:
            return "[图片]", mentions, ""
        if base == 48:
            return location_text(candidates), mentions, ""
        text = next((c for c in candidates if c), "")
        if base == 34:
            return voice_text(parsed), mentions, ""
        if base == 43:
            node = parsed.node("videomsg")
            fields = node.attrib if node is not None else {}
            duration, size = (
                int(value) if re.fullmatch(r"[0-9]{1,18}", value := fields.get(attr, "")) else 0
                for attr in ("playlength", "length")
            )
            packed_hashes = IMAGE_HASH.findall(packed)[:4] if isinstance(packed, bytes) else []
            hashes = list(dict.fromkeys(digest.decode().lower() for digest in packed_hashes))
            # XML hashes are sender-controlled. Only the local row can bind a cache entry.
            paths, cover = video_files(self.root.parent, hashes, created) if created is not None else ([], None)
            label = f"[视频 {duration}秒]" if duration else "[视频]"
            return label, mentions, "", dict(duration=duration, size=size, paths=paths, cover=cover)
        if base == 47:
            return emoji_label(parsed.node("emoji")), mentions, ""

        if base == 49:
            app = parsed.node("appmsg")
            if app is None:
                return (file_label(""), mentions, "") if sub == 6 else None
            text = (app.findtext("title") or "").lstrip()
            kind = xml_int(app, "type") or sub
            if kind == 6:
                return file_label(text), mentions, ""

        prefix = self.config["trigger_prefix"]
        prefixed = bool(prefix and text.startswith(prefix))
        if prefixed:
            text = text.removeprefix(prefix)
        text = self.strip_mentions(text, group, mentions)
        if not prefixed and prefix and text.startswith(prefix):
            text = text.removeprefix(prefix)
            prefixed = True
        bot = self.config["bot_wxid"]
        if prefixed and bot not in mentions:
            mentions += (bot,)
        text = text.strip()
        if base == 1:
            return (text, mentions, "") if text or mentions else None
        if kind == 19:
            summary = chat_record(app, text)
            result = summary, mentions, ""
            if include_forward_video:
                refs = chat_record_video_refs(app, limit_items=len(summary.splitlines()) - 1)
                if refs:
                    return (*result, None, False, None, None, refs)
            return result
        if kind == 51 or app.find("finderFeed") is not None:
            feed = app.find("finderFeed")
            details = finder_details(feed) if feed is not None else None
            result = finder_card(details), mentions, ""
            return (*result, None, False, details, None) if include_finder and details is not None else result
        if kind == 57:
            question, reply_id, quote_meta, is_image, finder, ref_share_card = quote(app.find("refermsg"), text)
            result = question, mentions, reply_id, quote_meta, is_image
            if include_finder:
                if ref_share_card:
                    return (*result, None, finder, None, ref_share_card)
                if finder:
                    return (*result, None, finder)
            return result
        if kind in (4, 5, 33, 36):
            return share(app, text, kind, parsed.node("appinfo")), mentions, ""
        if fallback := share(app, text, kind, parsed.node("appinfo"), require_link=True):
            return fallback, mentions, ""
