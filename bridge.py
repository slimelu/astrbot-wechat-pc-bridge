import asyncio
from wx_history import clean, late_voice
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, unquote
from urllib.request import url2pathname
from uuid import uuid4
import re
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
from weakref import WeakValueDictionary
from time import monotonic
from typing import NamedTuple

from onebot_protocol import FORWARD, QUERY, ImageGateDeferred, SEND, delivery_plan, response, segments, send_target
from runtime import DATA, ROOT, db_root, startup
from aiohttp import ClientError, ClientSession, WSMsgType
from dashboard import DashboardState, SNAPSHOT_TTL, serve_dashboard
from id_map import IdMap
import wx_desktop
from concurrent.futures import Future as MediaFuture
import wx_media
import wx_sender
from wx_reader import RECALL, SERVER_ID, Pat, Reader
from wx_media import local_video, video_files
from wx_document import OWNER_DOCUMENT_SUFFIXES, find_document, is_supported_document
from wx_history import group_history
from wx_voice import MAX_VOICE_BYTES, VoiceGateDeferred, find_voice, load_voice_pcm, virtual_mic_status, voice_source
from status_exporter import StatusExporter
from wx_sender import SendDeferred, Sender, account_pids, observe_foreground, status_windows
from onebot_text import redact_links

_temp = os.environ.get("WECHAT_BRIDGE_ATTACHMENT_DIR")
ATTACHMENT_DIR = Path(_temp).resolve() if _temp else wx_media.DATA / "tmp/outbound_media"
FULLSCREEN_WAIT = 90.0
REFOCUS_POLL = 0.25


def local_path(source):
    if source[:7].lower() == "file://":
        uri = urlsplit(source)
        if uri.netloc.lower() not in ("", "localhost") or uri.query or uri.fragment:
            raise ValueError("non-local URI")
        source = url2pathname(uri.path)
    path = Path(source)
    if (not path.is_absolute() or len(path.drive) != 2 or ":" in source[2:]
            or path.is_reserved() or ".." in path.parts):
        raise ValueError("invalid local path")
    return path


def voice_local_file(path, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        data = stream.read(limit + 1)
    return data if len(data) <= limit else None


def voice_input(source):
    if source.startswith("base64://"):
        return voice_source(source)
    try:
        path = local_path(source)
        if path.suffix.lower() in (".wav", ".mp3") and path.resolve(strict=True) == path:
            raw = voice_local_file(path, MAX_VOICE_BYTES)
            if raw and (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE"
                        or raw.startswith(b"ID3") or raw[:1] == b"\xff"):
                return raw
    except (OSError, ValueError):
        pass
    raise VoiceGateDeferred("voice_source_unavailable")


VOICE_MISSING = "[语音暂未下载或解码失败，请对方重发或改用文字，不要猜测内容]"
MAX_MESSAGE_ID = 2_147_483_647
RECALL_INDEX_TTL = 600
CACHE_LIMIT = 4096
CACHE_MEDIA_LIMIT = 32 * 1024 * 1024
OWNER_COMMAND = re.compile(r"/wx(批准|通过|忽略|屏蔽|移除|名单)(?=\s|$)")
WS_MAX_MSG_SIZE = 32 * 1024 * 1024


def image_segment(path):
    if path.name.startswith("emoticon_"):
        try:
            with path.open("rb") as image:
                raw = image.read(wx_media.MAX_EMOTICON_PNG + 1)
            if not raw or len(raw) > wx_media.MAX_EMOTICON_PNG:
                raise ValueError("invalid size")
        except (OSError, ValueError):
            return dict(type="text", data=dict(text="[动画表情]"))
        source = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        return dict(type="image", data=dict(file=source, sub_type=1))
    return dict(type="image", data=dict(file=path.as_uri()))


def pack_images(image):
    paths = image if isinstance(image, (list, tuple)) else ([image] if image is not None else [])
    return [image_segment(path) for path in paths]


def card_segment(card):
    payload = {key: redact_links(value, inbound=True) for key, value in card.items()}
    return {"type": "json", "data": {"data": json.dumps(payload, ensure_ascii=False)}}


def resolve_video(event):
    job = event.get("_video_job")
    if job is not None and job.done():
        event.pop("_video_job")
        if clip := Reader.ready_media(job):
            event["wx_video"] = clip
    return event.get("wx_video")


def public_message(event):
    return {key: value for key, value in event.items()
            if not key.startswith("_")}


class RecallEntry:
    def __init__(self):
        self.mids = {}  # insertion order, including provisional quote IDs
        self.local = self.source = None
        self.recalled = False
        self.updated = monotonic()


class RecallSource(NamedTuple):
    delivered_at: float
    message_id: int
    user_id: int
    group_id: int | None
    reported: bool = False


class QueuedSend(NamedTuple):
    request: dict
    arrived: float
    inbound: float
    generation: int


class Bridge:
    def __init__(self, config, ids, reader, sender):
        self.c, self.ids, self.reader, self.sender = config, ids, reader, sender
        if isinstance(sender, Sender):
            sender.reader = reader
        self.ws, self.cache = None, OrderedDict()
        self.send_lock = sender.lock if isinstance(sender, Sender) else asyncio.Lock()
        self.peer_locks = WeakValueDictionary()
        self.delivering = 0
        self.inbound, self.pending_mentions = {}, {}
        self.image_notices = OrderedDict()
        self.health = StatusExporter()
        dashboard_config = config.get("dashboard")
        self.dashboard = (DashboardState() if isinstance(dashboard_config, dict)
                          and dashboard_config.get("enabled") is True else None)
        self.ws_attempts = self.ws_reconnects = 0
        self.send_queue = None
        self.last_reason = None
        self.backoff_until = 0.0
        self.last_poll = None
        self.read_workers = {name: ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
                             for name in ("history", "voice")}
        self.read_tasks, self.voice_jobs = {}, {}
        self._probes = {}
        self.recalls = OrderedDict()
        self._inline_bytes = 0
        self.sends = deque()
        self.send_limits = tuple((seconds, int(config.get(f"max_sends_per_{name}", default)))
                                 for name, seconds, default in (("5min", 300, 24), ("hour", 3600, 90), ("day", 86400, 360)))
        self._reporting_message = {}
        self.system_queue = asyncio.Queue(maxsize=64)
        self.notifying = set()
        self.private_generation = {}
        self.seen = OrderedDict()
        # Older readers persisted the changing sort sequence as part of the row key.
        recent = ids.db.execute("SELECT source_key FROM seen ORDER BY seq DESC LIMIT 2001").fetchall()
        self.seen_spilled = len(recent) > 2000
        with ids.db:
            for (key,) in reversed(recent[:2000]):
                group = key.partition(":")[0]
                stable = self.group_source_keys(key, group, None)[0]
                if stable != key:
                    ids.db.execute("UPDATE OR IGNORE seen SET source_key=? WHERE source_key=?", (stable, key))
                self.seen[stable] = None

    def peer(self, kind, ident):
        return self.ids.to_wxid("group" if kind == "group" else "user", ident)

    def allowed_peer(self, kind, ident):
        chat = self.peer(kind, ident)
        if kind == "group":
            return chat in self.c["allowed_groups"]
        return bool(chat and chat != self.c["bot_wxid"] and self.private_status(chat) == "approved")

    def private_status(self, user):
        if user in self.c["owner_wxids"]:
            return "approved"
        row = self.ids.db.execute("SELECT status FROM private_acl WHERE wxid=?", (user,)).fetchone()
        if row and row[0] == "ignored":
            return "ignored"
        if user in self.c.get("allowed_private_wxids", ()):
            return "approved"
        return row[0] if row else "pending"

    def enqueue_system(self, owner, text, notice=None):
        if not owner or notice in self.notifying:
            return
        try:
            self.system_queue.put_nowait((owner, text, notice))
        except asyncio.QueueFull:
            logging.warning("微信内部通知队列已满")
        else:
            if notice is not None:
                self.notifying.add(notice)

    async def send_system(self, owner, text, notice):
        try:
            key = "private", self.ids.to_num("user", owner)
            async with self.peer_locks.setdefault(key, asyncio.Lock()):
                if notice is not None and not self.ids.db.execute(
                        "SELECT 1 FROM private_acl WHERE short_id=? AND status='pending' AND notified_at=0",
                        (notice,)).fetchone():
                    return
                started = monotonic()
                sent = await self.sender.send(owner, self.group_title(owner), redact_links(text), started + 20)
            if sent and notice is not None:
                with self.ids.db:
                    self.ids.db.execute(
                        "UPDATE private_acl SET notified_at=? WHERE short_id=? AND status='pending' AND notified_at=0",
                        (int(time.time()), notice))
            self.record_flow("out", "notice", started, 0 if sent else 1500)
            self.health.changed.set()
            if not sent:
                logging.warning("微信号主内部通知未送达")
        finally:
            self.notifying.discard(notice)

    async def system_delivery(self):
        while True:
            item = await self.system_queue.get()
            try:
                await self.send_system(*item)
            except Exception as exc:
                logging.warning("微信内部通知失败 (%s)", type(exc).__name__)
            finally:
                self.system_queue.task_done()

    def owner_command(self, text, match):
        command = match[1]
        db = self.ids.db
        tail = text[match.end():].strip()
        if command == "名单" and not tail:
            rows = db.execute("""SELECT short_id,status,nickname,remark FROM private_acl
                                 ORDER BY short_id DESC LIMIT 20""")
            labels = {"pending": "待审", "approved": "已放行", "ignored": "已忽略"}
            return "\n".join(f"#{n} {remark or nick} {labels[status]}" for n, status, nick, remark in rows) or "暂无动态私聊名单"
        if command == "名单" or not re.fullmatch(r"[0-9]{1,18}", tail):
            return "用法：/wx批准 N、/wx忽略 N、/wx移除 N、/wx名单"
        short_id = int(tail)
        status, label = {
            "批准": ("approved", "已放行"), "通过": ("approved", "已放行"),
            "忽略": ("ignored", "已忽略"), "屏蔽": ("ignored", "已忽略"),
            "移除": ("pending", "已移除，下条消息重新待审"),
        }[command]
        row = db.execute("SELECT wxid FROM private_acl WHERE short_id=?", (short_id,)).fetchone()
        if row is None:
            return f"未找到 #{short_id}"
        if command == "移除" and row[0] in self.c.get("allowed_private_wxids", ()):
            return f"#{short_id} 由静态名单放行，请在配置中移除"
        with db:
            db.execute("UPDATE private_acl SET status=?,notified_at=0,updated_at=? WHERE short_id=?",
                       (status, int(time.time()), short_id))
        self.health.changed.set()
        if status != "approved":
            self.private_generation[row[0]] = self.private_generation.get(row[0], 0) + 1
            key = ("private", self.ids.to_num("user", row[0]))
            self.inbound.pop(key, None)
        return f"#{short_id} {label}"

    def handle_local(self, chat, user, text):
        owners = self.c["owner_wxids"]
        if user in owners and (chat == user or chat in self.c["allowed_groups"]) and (match := OWNER_COMMAND.match(text)):
            self.enqueue_system(user, self.owner_command(text, match))
            return True
        if chat in self.c["allowed_groups"]:
            return False
        if user != chat:
            return True
        return self._check_private_acl(user, text)

    def _check_private_acl(self, user, text):
        owners = self.c["owner_wxids"]
        status = self.private_status(user)
        if status != "pending":
            return status == "ignored"
        nick = " ".join(self.reader.nicknames.get(user, "").split())[:40] or "未知"
        remark = " ".join(self.reader.remarks.get(user, "").split())[:40]
        db = self.ids.db
        with db:
            now = int(time.time())
            row = db.execute("""UPDATE private_acl SET nickname=?,remark=?,updated_at=? WHERE wxid=?
                                RETURNING short_id,notified_at,status""", (nick, remark, now, user)).fetchone()
            created = row is None
            if created:
                row = db.execute("""INSERT INTO private_acl(wxid,status,nickname,remark,updated_at)
                                    VALUES (?,'pending',?,?,?) RETURNING short_id,notified_at,status""",
                                 (user, nick, remark, now)).fetchone()
            n, notified, status = row
        if created:
            self.health.changed.set()
        if status != "pending":
            return status == "ignored"
        if not notified:
            owner = next(iter(owners), None)
            preview = " ".join(redact_links(text).split())[:30] or "[媒体消息]"
            remark_text = f"（备注：{remark}）" if remark else ""
            self.enqueue_system(owner, f"[微信私聊待审 #{n}] 昵称「{nick}」{remark_text} 发来：「{preview}」\n"
                                       f"回复 /wx批准 {n} 放行，/wx忽略 {n} 静默屏蔽", n)
        return True

    def mark_seen(self, *keys):
        with self.ids.db:
            self.ids.db.executemany("INSERT OR IGNORE INTO seen(source_key) VALUES (?)", ((key,) for key in keys))
        self.seen.update(dict.fromkeys(keys))
        while len(self.seen) > 2000:
            self.seen_spilled = True
            self.seen.popitem(last=False)

    def has_seen(self, key):
        # An interrupted poll can have more reported rows than fit in memory.
        return key in self.seen or (self.seen_spilled and self.ids.db.execute(
            "SELECT 1 FROM seen WHERE source_key=?", (key,)
        ).fetchone() is not None)

    def group_source_keys(self, key, group, server_id, *, private_message=False):
        if (group not in self.c["allowed_groups"] and not private_message) or not key.startswith(group + ":"):
            return (key,)
        location, pat, index = key.partition(":pat:")
        fields = location[len(group) + 1:].rsplit(":", 2)
        if len(fields) != 3 or not fields[1].isdigit():
            return (key,)
        shard, local, _ = fields
        suffix = pat + index
        row_key = f"{group}:{shard}:{local}{suffix}"
        if server_id and server_id > 0:
            return f"{group}:{server_id}{suffix}", row_key
        return (row_key,)

    def group(self, wxid):
        count = len(self.reader.members.get(wxid, []))
        return dict(group_id=self.ids.to_num("group", wxid), group_name=self.reader.names.get(wxid) or wxid,
                    member_count=count, max_member_count=count)

    def user(self, wxid, chat=None):
        user_id = (0 if not wxid else self.c["bot_self_id"] if wxid == self.c["bot_wxid"]
                   else self.ids.to_num("user", wxid))
        return dict(user_id=user_id, nickname=self.reader.display_name(wxid, chat))

    def member(self, group, wxid):
        role = "owner" if self.reader.owners.get(group) == wxid else "member"
        profile = self.user(wxid, group)
        card = self.reader.cards.get((group, wxid))
        return dict(profile, role=role, card=card if card == profile["nickname"] else "")

    def query(self, action, p, group):
        if action == "get_login_info":
            return self.user(self.c["bot_wxid"])
        if action == "get_version_info":
            return dict(app_name="WeChatBridge", app_version="1.7.0", protocol_version="v11")
        if action == "get_status":
            return self.voice_status()
        if action == "get_friend_list":
            if p.get("self_id") is not None and int(p["self_id"]) != self.c["bot_self_id"]:
                raise PermissionError
            approved = set(self.c["owner_wxids"]) | set(self.c.get("allowed_private_wxids", ()))
            approved.update(row[0] for row in self.ids.db.execute("SELECT wxid FROM private_acl WHERE status='approved'"))
            nick, remarks = self.reader.nicknames, self.reader.remarks
            return [dict(user_id=self.ids.to_num("user", user), nickname=clean(nick.get(user) or remarks.get(user) or "") or user,
                         remark=clean(remarks.get(user, "")))
                    for user in sorted(approved) if user and user != self.c["bot_wxid"]
                    and not user.endswith("@chatroom")
                    and self.private_status(user) == "approved"]
        if action == "get_group_list":
            return [self.group(g) for g in self.c["allowed_groups"]]
        if action == "get_group_info" and group:
            return self.group(group)
        if action in ("get_group_member_list", "get_group_member_info"):
            members = self.reader.members.get(group, ())
            group_id = int(p["group_id"])
            if action == "get_group_member_info":
                user = self.ids.to_wxid("user", int(p["user_id"]))
                return dict(self.member(group, user), group_id=group_id) if user and user in members else None
            return [dict(self.member(group, user), group_id=group_id) for user in members]
        if action == "get_stranger_info":
            user = self.ids.to_wxid("user", int(p["user_id"]))
            return self.user(user, group) if user else None
        if action == "get_wx_finder":
            message_id = int(p["message_id"])
            quoted = p.get("quoted")
            if quoted is not None and not isinstance(quoted, bool):
                raise ValueError("invalid quote selector")
            event = self.event(message_id)
            direct, embedded = (event or {}).get("_finder", (None, None))
            ref = next((int(s["data"]["id"]) for s in (event or {}).get("message", ())
                        if s["type"] == "reply"), None)
            reply = None if ref in self.recalled_ids else (self.cache.get(ref, {}).get("_finder", (None, None))[0] or embedded)
            return (reply or direct) if quoted is None else (reply if quoted else direct)
        if action != "get_group_info":
            raise LookupError

    def message_id(self, seed, *, exclude=None):
        message_id = seed % MAX_MESSAGE_ID + 1
        while (message_id in (self._reporting_message.get("message_id"), exclude) or message_id in self.cache
               or any(message_id in entry.mids for entry in self.recalls.values())):
            message_id = message_id % MAX_MESSAGE_ID + 1
        return message_id

    def message(self, message_id, group, user, created, text, mention=False, post_type="message", reply_svrid="",
                image=None, quote_meta=None, ref_image=None, wx_video=None, finder_meta=None, *, image_parts=None,
                ref_image_part=None, forward_videos=None, forward_cards=None, forward_images=None,
                share_card=None, ref_share_card=None):
        me = self.c["bot_self_id"]
        if share_card:
            label = re.sub(r"https?://[^\s<>]+", "", share_card["title"], flags=re.I).strip() or "未命名"
            text = f"[分享卡片：{label}]"
        text = redact_links(text, inbound=True)
        forward_text = text if forward_videos or forward_cards or forward_images is not None else None
        parts = []
        if mention is True:
            mention = (self.c["bot_wxid"],)
        for wxid in dict.fromkeys(mention or ()):
            qq = "all" if wxid == "notify@all" else str(self.user(wxid)["user_id"])
            parts.append(dict(type="at", data=dict(qq=qq)))
        raw = "".join("[CQ:at,qq=" + part["data"]["qq"] + "]" for part in parts)
        raw += text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
        if text or (not parts and image is None and not reply_svrid):
            parts.append(dict(type="text", data=dict(text=text)))
        if share_card:
            card = card_segment(share_card)
            parts.append(card)
            data = card["data"]["data"].replace("&", "&amp;").replace(",", "&#44;")
            raw += "[CQ:json,data=" + data.replace("[", "&#91;").replace("]", "&#93;") + "]"
        # A quote may contain copied images and signed metadata from its original.
        # Serve that material only through the live original message.
        if not reply_svrid:
            parts.extend(image_parts if image_parts is not None else pack_images(image))
        entry = self.recalls.get((group, str(reply_svrid)))
        recalled = next(iter(entry.mids)) if entry and entry.recalled else None
        reply_id = recalled or self._live_id(entry)
        if (reply_svrid and str(reply_svrid).isascii() and str(reply_svrid).isdecimal()
                and len(str(reply_svrid)) <= 19 and 0 < int(reply_svrid) <= 0x7FFFFFFFFFFFFFFF):
            if recalled is None and reply_id not in self.cache:
                reply_id = self.ids.quote_id(group, int(reply_svrid))
        finder, reply_finder = finder_meta or (None, None)
        original = self.cache.get(reply_id)
        if reply_id is not None and recalled is None and reply_id not in self.recalled_ids:
            if original is None and quote_meta is not None:
                ref_sender, ref_created, summary, *ref_videos = quote_meta
                if not ref_sender and group not in self.c["allowed_groups"]:
                    ref_sender = group
                original = self.message(reply_id, group, ref_sender, ref_created,
                                        "" if ref_image else summary, image=ref_image,
                                        post_type="message_sent" if ref_sender == self.c["bot_wxid"] else "message",
                                        wx_video=ref_videos[0] if ref_videos else None,
                                        finder_meta=(reply_finder, None), image_parts=ref_image_part,
                                        share_card=ref_share_card)
                if summary in ("[语音]", "[语音消息]"):
                    original["_wx_attachment"] = {"type": "voice", "server": int(reply_svrid)}
                self.remember(original, group, reply_svrid)
            elif original is not None and ref_image and not any(s["type"] == "image" for s in original["message"]):
                original["message"] = [*(ref_image_part or [image_segment(ref_image)]), *original["message"]]
                self.remember(original, group, reply_svrid)
            if original and quote_meta and len(quote_meta) > 3 and quote_meta[3]:
                if isinstance(quote_meta[3], MediaFuture):
                    original["_video_job"] = quote_meta[3]
                else:
                    original["wx_video"] = quote_meta[3]
        quoted_attachment = (original or {}).get("_wx_attachment")
        reply_video = None if recalled is not None or reply_id in self.recalled_ids else resolve_video(original or {})
        if recalled is not None or reply_id in self.recalled_ids:
            reply_finder = None
        elif original:
            reply_finder = original.get("_finder", (None, None))[0] or reply_finder
        if reply_id is not None:
            parts.insert(0, dict(type="reply", data=dict(id=str(reply_id))))
            raw = f"[CQ:reply,id={reply_id}]" + raw
        group_chat = group in self.c["allowed_groups"]
        sender = self.member(group, user) if group_chat else self.user(user)
        event = dict(time=int(created), self_id=me, post_type=post_type,
                     message_type="group" if group_chat else "private",
                     sub_type="normal" if group_chat else "friend",
                     message_id=message_id, user_id=sender["user_id"],
                     sender=sender, message=parts, font=0, raw_message=raw)
        if forward_text:
            parts.append({"type": "forward", "data": {"id": str(message_id)}})
            event["raw_message"] += f"[CQ:forward,id={message_id}]"
            event["_wx_forward"] = forward_text, forward_videos or {}, forward_cards or {}, forward_images or {}
        if isinstance(wx_video, MediaFuture):
            event["_video_job"] = wx_video
        elif wx_video is not None:
            event["wx_video"] = wx_video
            path = local_video(self.reader.root.parent, wx_video) if wx_video.get("paths") else None
            if path:
                parts.append({"type": "video", "data": {"file": path.resolve().as_uri()}})
        if reply_video:
            event["wx_reply_video"] = reply_video
        if (recalled is None and reply_id not in self.recalled_ids and reply_id is not None
                and not any(item["type"] == "image" for item in (original or {}).get("message", ()))
                and ((quoted_attachment or {}).get("type") == "document"
                     or quote_meta and quote_meta[2].startswith(("[文件:", "[文件]")))):
            event["wx_reply_document"] = True
            event["_wx_document_ref"] = (reply_id, int(reply_svrid))
        if finder or reply_finder:
            event["_finder"] = finder, reply_finder
            if finder:
                event["wx_finder"] = True
            if reply_finder:
                event["wx_reply_finder"] = True
        if group_chat:
            event["group_id"] = self.ids.to_num("group", group)
        elif post_type == "message_sent":
            event["target_id"] = self.user(group)["user_id"]
        return event

    @property
    def recalled_ids(self):
        return {mid for entry in tuple(self.recalls.values()) if entry.recalled for mid in tuple(entry.mids)}

    def _live_id(self, entry):
        if entry and not entry.recalled:
            return next((mid for mid in reversed(entry.mids) if mid in self.cache), None)

    def _entry(self, key):
        if key not in self.recalls:
            self.recalls[key] = RecallEntry()
        return self.recalls[key]

    def _bind_server(self, event, group, server_id):
        mid = event["message_id"]
        key = event["_server_key"] = group, str(server_id)
        self._entry(key).mids[mid] = None
        attachment = event.get("_wx_attachment")
        if attachment and attachment["type"] == "voice" and not attachment.get("server"):
            event["_wx_attachment"] = dict(attachment, server=server_id)

    def _forget(self, mid):
        event = self.cache.pop(mid, None)
        if event is None:
            return
        self._inline_bytes -= event.get("_inline_bytes", 0)
        key = event.get("_server_key")
        entry = self.recalls.get(key)
        if entry and not entry.recalled and not entry.source:
            entry.mids.pop(mid, None)
            if not entry.mids:
                del self.recalls[key]
        peer = self.event_peer(event)
        if self.pending_mentions.get(peer) == mid:
            del self.pending_mentions[peer]

    def remember(self, event, group=None, server_id=None):
        mid = event["message_id"]
        if self.cache.get(mid) is event:
            self._inline_bytes -= event.pop("_inline_bytes", 0)
        elif mid in self.cache:
            self._forget(mid)
        if server_id:
            entry = self.recalls.get((group, str(server_id)))
            if entry and entry.recalled:
                return
            self._bind_server(event, group, server_id)
        inline = sum(len(file) for item in event["message"] if item["type"] == "image"
                     and (file := item["data"].get("file", "")).startswith("data:"))
        if inline:
            event["_inline_bytes"] = inline
            self._inline_bytes += inline
        self.cache[mid] = event
        while len(self.cache) > CACHE_LIMIT or self._inline_bytes > CACHE_MEDIA_LIMIT:
            self._forget(next(iter(self.cache)))
        if len(self.recalls) > CACHE_LIMIT * 2:
            self._trim_recalls()

    def _trim_recalls(self):
        cutoff = monotonic() - RECALL_INDEX_TTL
        for key, entry in list(self.recalls.items()):
            expired = not entry.recalled and entry.updated < cutoff
            if (expired or len(self.recalls) > CACHE_LIMIT * 2) and not self._live_id(entry):
                del self.recalls[key]
        if getattr(self.reader, "awaiting_ids", None):
            self.reader.awaiting_ids.intersection_update(
                e.local for e in self.recalls.values() if e.source and e.updated >= cutoff)

    def _rebase_rows(self, tables):
        # Only local row numbers can be reused after a table is replaced.
        prefixes = tuple(f"{chat}:{shard}:" for shard, chat in tables)
        with self.ids.db:
            stale = [key for key, in self.ids.db.execute("SELECT source_key FROM seen")
                     if key.startswith(prefixes)]
            self.ids.db.executemany("DELETE FROM seen WHERE source_key=?", ((key,) for key in stale))
        for key in stale:
            self.seen.pop(key, None)
        for key, entry in list(self.recalls.items()):
            if entry.local and entry.local.startswith(prefixes):
                if isinstance(key, tuple):
                    entry.local = None
                else:
                    del self.recalls[key]
        for key in tuple(self.voice_jobs):
            if key.startswith(prefixes):
                self.voice_jobs.pop(key).cancel()
        self._trim_recalls()
        tables.clear()

    def _index_rows(self, rows):
        # Bind late server IDs before processing any recall, even if the body
        # has already been evicted or the recall arrived on a different shard.
        identities, recalls, late = {}, {}, []
        for row in rows:
            if row.text is RECALL:
                continue
            normal = not isinstance(row.text, Pat)
            keys = identities[row.key] = self.group_source_keys(
                row.key, row.chat, row.server_id, private_message=normal)
            if normal and len(keys) == 2 and (pending := self.recalls.pop(keys[-1], None)):
                server = row.chat, str(row.server_id)
                entry = self._entry(server)
                entry.source, entry.local = pending.source or entry.source, keys[-1]
                entry.mids.update(pending.mids)
                if pending.source and (cached := self.cache.get(pending.source.message_id)):
                    self._bind_server(cached, row.chat, row.server_id)
                if entry.recalled or pending.recalled:
                    late.append(row._replace(text=RECALL, key=keys[-1]))
            elif normal and len(keys) == 2:
                entry = self.recalls.get((row.chat, str(row.server_id)))
                if entry and entry.recalled and entry.local == keys[-1] and entry.source and not entry.source.reported:
                    late.append(row._replace(text=RECALL, key=keys[-1]))
        if late:
            rows = [*rows, *late]
        for row in rows:
            if row.text is not RECALL:
                continue
            server = (row.chat, str(row.server_id)) if row.server_id and row.server_id > 0 else None
            key = server or next((k for k, e in self.recalls.items() if e.local == row.key), row.key)
            if server and (pending := self.recalls.pop(row.key, None)):
                entry = self._entry(server)
                entry.source, entry.local = pending.source or entry.source, row.key
                entry.mids.update(pending.mids)
            recalls[row.key] = key
            entry = self.recalls.get(key)
            mid = entry.source.message_id if entry and entry.source else None
            self.purge_recall(mid, key)
        return rows, identities, recalls

    def purge_recall(self, mid, server_key=None):
        key = server_key or self.cache.get(mid, {}).get("_server_key")
        if key is None:
            if mid is None:
                return
            key = next((k for k, e in self.recalls.items() if mid in e.mids), str(mid))
        entry = self._entry(key)
        if mid is not None:
            entry.mids[mid] = None
        if isinstance(key, tuple):
            alias = self.ids.quote_id(key[0], int(key[1]), create=not entry.mids)
            if alias is not None:
                entry.mids[alias] = None
        if isinstance(key, str):
            entry.local = key
        entry.recalled = True
        entry.updated = monotonic()
        self.recalls.move_to_end(key)
        mids = entry.mids
        if len(self.recalls) > CACHE_LIMIT * 2:
            self._trim_recalls()
        for ident in mids:
            self._forget(ident)
        for event in self.cache.values():
            if any(s["type"] == "reply" and int(s["data"]["id"]) in mids for s in event["message"]):
                event.pop("wx_reply_video", None)
                event.pop("wx_reply_finder", None)
                if "_finder" in event:
                    event["_finder"] = (event["_finder"][0], None)
            if event.get("_wx_document_ref", (None,))[0] in mids:
                event.pop("_wx_document_ref", None)
                event.pop("wx_reply_document", None)

    def pat_notice(self, chat, actor, created, pat):
        bot = self.c["bot_wxid"]
        group = chat in self.c["allowed_groups"]
        if pat.target != bot or actor == bot or not group and (chat.endswith("@chatroom") or chat != actor):
            return None
        if not group and self._check_private_acl(actor, pat.text):
            return None
        sender = self.member(chat, actor) if group else self.user(actor)
        peer = self.ids.to_num("group", chat) if group else sender["user_id"]
        if ("group" if group else "private", peer) in self.pending_mentions:
            return None
        event = dict(time=created, self_id=self.c["bot_self_id"], post_type="notice",
                     notice_type="notify", sub_type="poke", target_id=self.c["bot_self_id"],
                     user_id=sender["user_id"], sender_name=sender.get("card") or sender["nickname"])
        if group:
            event["group_id"] = self.ids.to_num("group", chat)
        return event

    def recall_notice(self, key, chat):
        entry = self.recalls.get(key)
        source = entry and entry.source
        if source is None or source.reported or (chat not in self.c["allowed_groups"]
                                          and self.private_status(chat) != "approved"):
            return None
        notice = dict(time=int(time.time()), self_id=self.c["bot_self_id"], post_type="notice",
                      notice_type="friend_recall", user_id=source.user_id, message_id=source.message_id)
        if source.group_id is not None:
            notice.update(notice_type="group_recall", group_id=source.group_id, operator_id=source.user_id)
        return notice

    def document_wake(self, group, created, text, ref, direct):
        if group not in self.c["allowed_groups"] or direct or not text.strip():
            return False
        if ref and ref[2].startswith(("[文件:", "[文件]")):
            return True
        group_id = self.ids.to_num("group", group)
        title_query = text.casefold().strip()
        return any(
            cached.get("group_id") == group_id and -2 <= created - cached["time"] <= 600
            and (cached["_wx_attachment"]["title"].casefold() in title_query or title_query in {"@", "＠"})
            for cached in reversed(self.cache.values())
            if (cached.get("_wx_attachment") or {}).get("type") == "document"
        )

    async def owner_document_path(self, chat, user, created, attachment, reply_svrid):
        """Resolve only the current private owner's upload from the account cache."""
        if (
            chat != user or chat in self.c["allowed_groups"]
            or user not in self.c["owner_wxids"] or reply_svrid
            or not attachment or attachment.get("type") != "document"
            or attachment.get("created") != created
        ):
            return None
        title, size, digest = (attachment.get(key) for key in ("title", "size", "md5"))
        if not is_supported_document(title, size, digest) or Path(title).suffix.lower() not in OWNER_DOCUMENT_SUFFIXES:
            return None
        args = self.reader.root.parent, title, created, size, digest
        if path := await asyncio.to_thread(find_document, *args):
            return path
        # The DB row can arrive just before the local attachment is written.
        await asyncio.sleep(0.35)
        return await asyncio.to_thread(find_document, *args)

    async def poll(self):
        next_cleanup = float("-inf")
        acl_revision = None
        while True:
            try:
                observe_foreground()
                if monotonic() >= next_cleanup:
                    await asyncio.to_thread(wx_media.cleanup_media)
                    self._trim_recalls()
                    next_cleanup = monotonic() + 60
                ws = self.ws
                if isinstance(self.reader, Reader) and (acl_revision != self.ids.db.total_changes
                                                        or self.reader.config is not self.c):
                    # ACL writes share this connection. Hot configuration swaps the dict.
                    acl_revision = self.ids.db.total_changes
                    acl = dict(self.ids.db.execute("SELECT wxid, status FROM private_acl "
                                                   "WHERE status IN ('approved', 'ignored')"))
                    self.reader.media_private = (
                        set(self.c["owner_wxids"])
                        | {user for user in self.c.get("allowed_private_wxids", ()) if acl.get(user) != "ignored"}
                        | {user for user, status in acl.items() if status == "approved"}
                    )
                    self.reader.config = self.c
                names_before = self.reader.names if isinstance(self.reader, Reader) else None
                rows, commit = await asyncio.to_thread(self.reader.poll)
                self.last_poll = monotonic()
                if names_before is not None and names_before is not self.reader.names:
                    self.health.changed.set()
                if isinstance(self.reader, Reader) and (rebased := getattr(self.reader, "rebased", None)):
                    self._rebase_rows(rebased)
                if await self._report_rows(ws, rows):
                    commit()
                    if self.seen_spilled:
                        with self.ids.db:
                            self.ids.db.execute("DELETE FROM seen WHERE seq < (SELECT seq FROM seen ORDER BY seq DESC LIMIT 1 OFFSET 1999)")
                        self.seen = OrderedDict.fromkeys(row[0] for row in self.ids.db.execute("SELECT source_key FROM seen ORDER BY seq"))
                        self.seen_spilled = False
            except Exception as exc:
                self.last_poll = None
                logging.warning("微信轮询失败，下轮重试 (%s)", type(exc).__name__)
            await asyncio.sleep(self.c["poll_interval_sec"])

    async def _report_rows(self, ws, rows):
        complete, voice_pending = True, set()
        rows, identities, recalled_rows = self._index_rows(rows)
        for row in rows:
            started = monotonic()
            key, group, user, created = row.key, row.chat, row.sender, row.created
            text, mention, server_id, reply_svrid = row.text, row.mentions, row.server_id, row.reply_server_id
            if text is RECALL:
                key = recalled_rows[key]
                notice = self.recall_notice(key, group)
                if notice is None:
                    continue
                complete = complete and await self._report(ws, notice, "recall", started)
                if complete:
                    entry = self.recalls[key]
                    entry.source = entry.source._replace(reported=True)
                continue
            is_pat = isinstance(text, Pat)
            keys = identities[key]
            missing = [source for source in keys if not self.has_seen(source)]
            indexed = self.recalls.get((group, str(server_id)) if server_id and server_id > 0 else keys[-1])
            if (text is SERVER_ID or len(missing) < len(keys)
                    or not is_pat and (keys[-1] in recalled_rows or indexed and indexed.recalled)):
                # Record the new identity when the same row gains its server ID.
                if missing:
                    self.mark_seen(*missing)
                continue
            if is_pat:
                notice = self.pat_notice(group, user, created, text)
                handled = notice is None
            else:
                handled = self.handle_local(group, user, text)
            if handled:
                self.mark_seen(*keys)
                continue
            if not complete or ws is None or self.ws is not ws or ws.closed:
                complete = False
                continue
            if is_pat:
                complete = await self._report(ws, notice, "pat", started)
                if complete:
                    self.mark_seen(*keys)
                continue
            wav = None
            if row.attachment and row.attachment["type"] == "voice" and row.attachment.get("server", server_id):
                if key not in self.voice_jobs and len(self.voice_jobs) < 4:
                    self.voice_jobs[key] = asyncio.create_task(self.decode_voice(group, row.attachment))
                job = self.voice_jobs.get(key)
                if job is None or not job.done():
                    voice_pending.add(key)
                    continue
                wav = job.result()
            seed = int.from_bytes(hashlib.blake2b(keys[0].encode(), digest_size=6).digest(), "big")
            attachment = row.attachment
            ref = row.quote_meta
            if self.document_wake(group, created, text, ref, attachment):
                mention = (*mention, self.c["bot_wxid"])
            was_group = group in self.c["allowed_groups"]
            generation = self.private_generation.get(group, 0)
            owner_document = await self.owner_document_path(group, user, created, attachment, reply_svrid)
            image, ref_image = row.image, row.ref_image
            if reply_svrid and image is not None and ref_image is None:
                image, ref_image = None, image
            prepared, prepared_ref = await asyncio.to_thread(
                lambda: (pack_images(image), pack_images(ref_image))
            ) if image is not None or ref_image is not None else ([], [])
            if (self.private_generation.get(group, 0) != generation
                    or was_group and group not in self.c["allowed_groups"]
                    or not was_group and self.private_status(group) != "approved"):
                self.mark_seen(*keys)
                continue
            if self.ws is not ws or ws.closed:
                complete = False
                continue
            message_id = self.message_id(seed)
            if attachment and attachment["type"] == "voice" and not wav:
                text = VOICE_MISSING
            event = self.message(message_id, group, user, created, text, mention, reply_svrid=reply_svrid,
                                 image_parts=prepared, ref_image_part=prepared_ref,
                                 image=image, quote_meta=ref, ref_image=ref_image,
                                 wx_video=row.video, finder_meta=row.finder_meta, forward_videos=row.forward_videos,
                                 forward_cards=row.forward_cards, forward_images=row.forward_images or ({} if row.forward_details else None),
                                 share_card=row.share_card,
                                 ref_share_card=row.ref_share_card)
            if row.forward_details:
                event["_forward_details"] = row.forward_details
            if attachment:
                event["_wx_attachment"] = attachment
            if wav:
                event["message"].append({"type": "record", "data": {"file": Path(wav).resolve().as_uri()}})
            flow_kind = ("voice" if attachment and attachment["type"] == "voice" else
                         "forward" if "_wx_forward" in event else
                         "image" if image or ref_image else "video" if row.video else
                         "file" if attachment else
                         "card" if row.finder_meta or row.share_card or row.ref_share_card else "text")
            if not await self._report(ws, event, flow_kind, started, owner_document):
                complete = False
                continue
            self.mark_seen(*keys)
            self.voice_jobs.pop(key, None)
            self.remember(event, group, server_id)
            if event["message_type"] == "group":
                peer = ("group", event["group_id"])
                if mention is True or self.c["bot_wxid"] in (mention or ()):
                    self.pending_mentions[peer] = message_id
                else:
                    self.pending_mentions.pop(peer, None)
            server = event.get("_server_key")
            entry = self._entry(server or keys[-1])
            entry.local = keys[-1]
            entry.mids[message_id] = None
            entry.updated = monotonic()
            entry.source = RecallSource(entry.updated, message_id, event["user_id"], event.get("group_id"))
            if not server and key != keys[-1] and isinstance(self.reader, Reader):
                self.reader.awaiting_ids.add(keys[-1])
        for key in self.voice_jobs.keys() - voice_pending:
            self.voice_jobs.pop(key).cancel()
        if len(self.recalls) > CACHE_LIMIT * 2:
            self._trim_recalls()
        return complete and not voice_pending

    async def _report(self, ws, event, kind, started, owner_document=None):
        if ws is None or self.ws is not ws or ws.closed:
            return False
        if event.get("sub_type") == "poke":
            peer = ("group", event["group_id"]) if "group_id" in event else ("private", event["user_id"])
            window = self.reply_window(peer, event)
        elif event["post_type"] == "notice":
            window = nullcontext(event)
        else:
            window = self.reporting(event, owner_document_path=owner_document)
        try:
            with window as payload:
                await ws.send_json(payload)
        except (ClientError, OSError):
            self.record_flow("in", kind, started, 1500)
            logging.warning("OneBot %s上报中断", {"recall": "撤回", "pat": "拍一拍"}.get(kind, ""))
            return False
        self.record_flow("in", kind, started, 0)
        return True

    async def respond(self, ws, echo, code, data=None, *, message=None):
        response = dict(status="failed" if code else "ok", retcode=code, data=data, echo=echo)
        if message:
            response["message"] = response["wording"] = message
        await ws.send_json(response)

    @contextmanager
    def reporting(self, event, *, owner_document_path=None):
        key = (event["message_type"], event.get("group_id", event["user_id"]))
        if not self.allowed_peer(*key):
            raise PermissionError("unauthorized event")
        with self.reply_window(key):
            payload = public_message(event)
            if owner_document_path is not None:
                payload["wx_document_path"] = str(owner_document_path)
            self._reporting_message = event
            try:
                yield payload
            finally:
                self._reporting_message = {}

    @contextmanager
    def reply_window(self, key, payload=None):
        previous = self.inbound.get(key)
        stamp = self.inbound[key] = monotonic()
        try:
            yield payload
        except BaseException:
            if self.inbound.get(key) == stamp:
                if previous is None:
                    self.inbound.pop(key, None)
                else:
                    self.inbound[key] = previous
            raise

    def event(self, mid):
        return self._reporting_message if mid == self._reporting_message.get("message_id") else self.cache.get(mid)

    def event_peer(self, event):
        return event["message_type"], event.get("group_id", event.get("target_id", event["user_id"]))

    def recent_events(self):
        current = self._reporting_message
        if current:
            yield current
        for event in reversed(self.cache.values()):
            if event["message_id"] != current.get("message_id"):
                yield event

    def cached_image_info(self, params):
        # Resolve only locators issued by live, authorized events. Never open a caller path.
        locator = params.get("file") or params.get("file_id")
        if not isinstance(locator, str) or not locator:
            raise KeyError
        try:
            source = locator if locator[:7].lower() == "file://" else unquote(locator)
            requested = None if Path(locator).name == locator else local_path(source)
        except ValueError:
            raise KeyError from None
        name = requested.name if requested else locator
        if not re.fullmatch(r"[\w.-]+\.(?:jpg|jpeg|png|bmp|gif|webp)", name, re.I):
            raise KeyError
        for folder in ("inbound_media", "outbound_media"):
            path = wx_media.DATA / "tmp" / folder / name
            uri = path.as_uri()
            if requested is not None and requested != path:
                continue
            blocked = self.recalled_ids
            for event in self.recent_events():
                if event["message_id"] in blocked:
                    continue
                forward = event.get("_wx_forward")
                if not (forward and path in forward[3].values() or any(
                        part["type"] == "image" and part["data"].get("file") == uri
                        for part in event["message"])):
                    continue
                key = self.event_peer(event)
                if params.get("group_id") is not None:
                    if key != ("group", int(params["group_id"])):
                        continue
                elif params.get("user_id") is not None and key != ("private", int(params["user_id"])):
                    continue
                if self.allowed_peer(*key):
                    try:
                        if path.is_file() and not path.is_symlink() and path.resolve().parent == path.parent.resolve():
                            return dict(file=str(path), url=uri, file_size=path.stat().st_size)
                    except OSError:
                        break
        raise KeyError

    def queried_message(self, event):
        resolve_video(event)
        result = public_message(event)
        ref = next((int(s["data"]["id"]) for s in event["message"] if s["type"] == "reply"), None)
        original = self.cache.get(ref)
        if original and ref not in self.recalled_ids and self.event_peer(original) == self.event_peer(event):
            if clip := resolve_video(original):
                result["wx_reply_video"] = clip
        for key in ("wx_video", "wx_reply_video"):
            info = result.get(key)
            if not info or not info.get("paths"):
                continue
            account = self.reader.root.parent
            path = local_video(account, info)
            if key == "wx_video":
                parts = [part for part in event["message"] if part["type"] != "video"]
                if path:
                    parts.append({"type": "video", "data": {"file": path.as_uri()}})
                result["message"] = parts
            if not path and not (info.get("cover") and Path(info["cover"]).is_file()):
                first = Path(info["paths"][0])
                if first.parent.parent == account / "msg/video":
                    try:
                        created = time.mktime(time.strptime(first.parent.name, "%Y-%m"))
                        _, cover = video_files(account, [Path(p).stem for p in info["paths"]], created)
                        if cover:
                            result[key] = dict(info, cover=cover)
                    except (ValueError, OSError, OverflowError):
                        pass
        return result

    def query_events(self, action, params):
        if params.get("self_id") is not None and int(params["self_id"]) != self.c["bot_self_id"]:
            raise PermissionError
        if action == "get_image":
            return self.cached_image_info(params)
        if action in {"get_group_msg_history", "get_friend_msg_history"}:
            key = (("group", int(params["group_id"])) if action == "get_group_msg_history"
                   else ("private", int(params["user_id"])))
            if not self.allowed_peer(*key):
                raise PermissionError
            seq = int(params.get("message_seq") or 0) or int(params.get("message_id") or 0)
            default_count = 1 if seq and key[0] == "private" else 20
            count = min(100, max(1, int(default_count if params.get("count") is None else params["count"])))
            blocked = self.recalled_ids
            history = [event for event in self.recent_events()
                       if (seq or event["message_id"] > 0)
                       and event["message_id"] not in blocked and self.event_peer(event) == key
                       and (key[0] == "private" or seq or event["post_type"] == "message")]
            history.reverse()
            if seq:
                end = next((i + 1 for i, event in enumerate(history)
                            if int(event.get("message_seq", event["message_id"])) == seq), None)
                if end is None:
                    raise KeyError
                history = history[:end]
            messages = [self.queried_message(event) for event in history[-count:]]
            if params.get("parse_mult_msg") in (True, "true", "1"):
                for event, message in zip(history[-count:], messages):
                    if event.get("_wx_forward"):
                        message["message"] = [
                            {**item, "data": {**item["data"], "content": self.forward_nodes(event)}}
                            if item["type"] == "forward" else item for item in event["message"]]
            return {"messages": messages}
        mid = int(params["id"] if action == "get_forward_msg" and "id" in params else params["message_id"])
        event = self.event(mid)
        if mid in self.recalled_ids:
            raise PermissionError
        if event is None:
            raise KeyError
        if not self.allowed_peer(*self.event_peer(event)):
            raise PermissionError
        if action == "get_wx_finder":
            return self.query(action, params, None)
        if action == "get_forward_msg":
            return {"messages": self.forward_nodes(event)}
        return self.queried_message(event)

    def forward_nodes(self, event):
        peer = self.event_peer(event)
        chat = self.peer(*peer)

        def details(index):
            lines = []
            for value in event.get("_forward_details", {}).get(index, ()):
                if isinstance(value, str):
                    lines.append(value)
                elif value[0] == "document":
                    source, excerpt = event.get("_excerpts", {}).get(value, (None, None))
                    if source and source not in self.recalled_ids and source in self.cache:
                        lines.append(excerpt)
                elif value[0] == "quote":
                    mid = self._live_id(self.recalls.get((chat, value[1])))
                    seen = set()
                    while mid and len(seen) < 3 and mid not in seen and mid not in self.recalled_ids:
                        original = self.cache.get(mid)
                        if not original or self.event_peer(original) != peer:
                            break
                        seen.add(mid)
                        lines.append(self.inbound_quote_summary(original))
                        mid = next((int(s["data"]["id"]) for s in original["message"] if s["type"] == "reply"), None)
            return redact_links(" ".join(lines)[:1000], inbound=True)

        if (forward := event.get("_wx_forward")) is not None:
            text, refs, cards, images = forward
            messages = []
            for index, line in enumerate(text.splitlines()[1:]):
                who, sep, body = line.partition("：")
                if not sep:
                    who, body = "", line
                if path := images.get(index):
                    content = [image_segment(path)] if path.is_file() else segments(body, True)
                elif locator := refs.get(index):
                    field = "file" if locator.startswith("file:///") else "url"
                    content = [{"type": "video", "data": {field: locator}}]
                else:
                    content = segments(body, True)
                if extra := details(index):
                    content.extend(segments(" " + extra, True))
                if card := cards.get(index):
                    content.append(card_segment(card))
                messages.append({"type": "node", "data": {"nickname": who, "content": content}})
            return messages
        for item in event["message"]:
            if item["type"] == "text" and item["data"]["text"].startswith("[合并转发"):
                return [{"type": "node", "data": {"content": segments(line, True)}}
                                     for line in item["data"]["text"].splitlines()[1:]]
        raise KeyError

    def scoped_message(self, message_id, group, user_id):
        if message_id in self.recalled_ids:
            return None
        event = self.event(message_id)
        if not event or event.get("post_type") != "message":
            return None
        if group:
            return event if (group in self.c["allowed_groups"]
                             and event.get("group_id") == self.ids.to_num("group", group)
                             and (user_id is None or event.get("user_id") == user_id)) else None
        user = self.ids.to_wxid("user", user_id)
        if user and self.private_status(user) == "approved" and event.get("message_type") == "private":
            return event if event.get("user_id") == user_id else None
        return None
    
    async def decode_voice(self, chat, attachment):
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self.read_workers["voice"], self.read_attachment, chat, attachment)
        except Exception as exc:
            logging.warning("微信语音读取失败 (%s)", type(exc).__name__)
            return None

    def read_attachment(self, chat, attachment):
        kind = attachment["type"]
        if kind == "document":
            script = "wx_document.py"
            payload = json.dumps(dict(account=str(self.reader.root.parent), metadata=attachment)).encode()
        else:
            if not attachment.get("server"):
                return None
            script = "wx_voice.py"
            payload = find_voice(self.reader, chat, attachment["server"])
            if not payload:
                return None
        child = subprocess.run(
            [str(wx_media._media_python()), "-B", str(Path(__file__).with_name(script))],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8 if kind == "document" else 3, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if kind == "document":
            return child.stdout.decode("utf-8")
        path = wx_media._cache_dir("inbound_voice") / (uuid4().hex + ".wav")
        path.write_bytes(child.stdout)
        return str(path)
    
    async def start_read(self, ws, echo, p, group):
        message_id = int(p["message_id"])
        user_id = int(p.get("user_id") or 0)
        if user_id <= 0:
            await self.respond(ws, echo, 1403)
            return
        # An explicitly supplied group must resolve in the bridge allowlist.
        current = None if p.get("group_id") and not group else self.scoped_message(message_id, group, user_id)
        if current is None:
            await self.respond(ws, echo, 1403)
            return
        if group is None:
            await self.respond(ws, echo, 1403)
            return
        lane, work = "history", group_history
        args = self.reader, group, p.get("hours"), p.get("limit"), p.get("keyword")
        if lane in self.read_tasks and not self.read_tasks[lane].done():
            await self.respond(ws, echo, 1503)
            return
    
        request_peer = self.event_peer(current)
        subject = self.peer(*request_peer)
        generation = self.private_generation.get(subject, 0)
        async def respond():
            try:
                data = await asyncio.get_running_loop().run_in_executor(self.read_workers[lane], work, *args)
                if not ws.closed:
                    if (generation != self.private_generation.get(subject, 0) or not self.allowed_peer(*request_peer)
                            or message_id in self.recalled_ids):
                        await self.respond(ws, echo, 1403)
                    else:
                        await self.respond(ws, echo, 0, data)
            except Exception as exc:
                logging.warning("微信读取失败 (%s)", type(exc).__name__)
                if not ws.closed:
                    try:
                        await self.respond(ws, echo, 1500)
                    except Exception as exc:
                        logging.warning("微信读取应答失败 (%s)", type(exc).__name__)
    
        self.read_tasks[lane] = asyncio.create_task(respond())

    def recover_voice(self, chat, server):
        text = late_voice(self.reader, chat, server)
        if text is RECALL or text and text != "[语音消息]":
            return text, None
        return None, self.read_attachment(chat, {"type": "voice", "server": server})

    async def enrich_query(self, action, params):
        # Only run after query_events has authorized this exact message.
        mid = int(params["id"] if action == "get_forward_msg" and "id" in params else params["message_id"])
        event = self.event(mid)
        peer = self.event_peer(event)
        chat = self.peer(*peer)
        generation = self.private_generation.get(chat, 0)

        def live():
            return (self.event(mid) is event and mid not in self.recalled_ids and self.allowed_peer(*peer)
                    and self.private_generation.get(chat, 0) == generation)

        attachment = event.get("_wx_attachment", {})
        if (action == "get_msg" and attachment.get("type") == "voice" and attachment.get("server")
                and not any(s["type"] == "record" and local_path(s["data"]["file"]).is_file()
                            for s in event["message"])):
            try:
                text, wav = await self._probe(3.5, self.recover_voice, chat, attachment["server"])
            except Exception as exc:
                logging.info("语音回查不可用 (%s)", type(exc).__name__)
                text = wav = None
            if text is RECALL and live():
                self.purge_recall(mid, (chat, str(attachment["server"])))
            if not live() or text is RECALL:
                raise PermissionError
            body = redact_links(text, inbound=True) if text else "[语音消息]" if wav else VOICE_MISSING
            parts = [s for s in event["message"] if s["type"] not in {"text", "record"}]
            parts.extend(segments(body, True))
            if wav:
                parts.append(dict(type="record", data=dict(file=Path(wav).resolve().as_uri())))
            if text:
                event.pop("_wx_attachment", None)
            event["message"] = parts
            event["raw_message"] = "".join("[CQ:at,qq=" + s["data"]["qq"] + "]" for s in parts if s["type"] == "at")
            event["raw_message"] += body.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
        if action == "get_forward_msg" and event.get("_forward_details"):
            # A forwarded filename/hash alone cannot authorize an account-wide lookup.
            wanted = {v for lines in event["_forward_details"].values() for v in lines
                      if isinstance(v, tuple) and v[0] == "document"} - event.get("_excerpts", {}).keys()
            deadline = monotonic() + 2.5
            for source in reversed(list(self.cache.values()) if wanted else []):
                if not wanted or monotonic() >= deadline:
                    break
                doc = source.get("_wx_attachment", {})
                if doc.get("type") != "document" or self.event_peer(source) != peer:
                    continue
                key = ("document", doc.get("title"), doc.get("size"), (doc.get("md5") or "").lower())
                if key not in wanted:
                    continue
                wanted.remove(key)
                try:
                    excerpt = await self._probe(max(0.01, deadline - monotonic()), self.read_attachment, chat, doc)
                except Exception as exc:
                    logging.info("转发文档回查不可用 (%s)", type(exc).__name__)
                    continue
                if not live():
                    raise PermissionError
                sid = source["message_id"]
                if excerpt and self.cache.get(sid) is source and sid not in self.recalled_ids:
                    event.setdefault("_excerpts", {})[key] = sid, clean(excerpt[:500])[:320]
        if not live():
            raise PermissionError

    async def receive(self, ws, queue):
        async for frame in ws:
            if frame.type != WSMsgType.TEXT:
                continue
            echo = None
            try:
                request = frame.json()
                echo = request.get("echo")
                action, params = request["action"], request.get("params")
                if params is None:
                    params = {}
                if not isinstance(params, dict):
                    raise ValueError("invalid params")
                if action in SEND:
                    if queue.maxsize and queue.qsize() + self.delivering >= queue.maxsize:
                        raise asyncio.QueueFull
                    queue.put_nowait(self.queue_send({**request, "params": params}))
                    continue
                group = self.peer("group", int(params.get("group_id") or 0))
                group = group if group in self.c["allowed_groups"] else None
                if action == "wx_get_group_history":
                    await self.start_read(ws, echo, params, group)
                    continue
                if action in QUERY:
                    data = self.query_events(action, params)
                    if action in {"get_msg", "get_forward_msg"}:
                        await self.enrich_query(action, params)
                        data = self.query_events(action, params)
                elif action == "get_status":
                    kind = "group" if params.get("group_id") else "private"
                    ident = params.get("group_id") if kind == "group" else params.get("user_id")
                    target = None
                    if ident:
                        chat = group if kind == "group" else self.peer(kind, int(ident))
                        target = chat, self.group_title(chat) if self.allowed_peer(kind, int(ident)) else None
                    try:
                        data = await self._probe(0.60, self.voice_status, target)
                    except TimeoutError:
                        data = dict(**self.business_status(), wx_voice_ready=False, wx_voice_gate_reason="idle_probe_timeout")
                else:
                    data = self.query(action, params, group)
                if data is None:
                    raise KeyError
                await self.respond(ws, echo, 0, data)
            except PermissionError:
                await self.respond(ws, echo, 1403)
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                await self.respond(ws, echo, 1400)
            except LookupError:
                await self.respond(ws, echo, 1404)
            except asyncio.QueueFull:
                await self.respond(ws, echo, 1503)
            except Exception as exc:
                logging.warning("微信请求处理失败 (%s)", type(exc).__name__)
                await self.respond(ws, echo, 1500)

    def group_title(self, group):
        unique = getattr(self.reader, "unique_title", None)
        return unique(group) if callable(unique) else self.reader.names.get(group)

    async def deliver_images(self, chat, source, until, guard, *, prepared=None):
        sender = self.sender
        if self.images_paused():
            raise ImageGateDeferred("manual_pause")
        if not await sender.pace(chat, until):
            raise RuntimeError("image delivery expired")
        title = self.group_title(chat)

        def active():
            return guard() and not self.images_paused() and self.group_title(chat) == title

        if self.images_paused():
            raise ImageGateDeferred("manual_pause")

        if not title:
            raise ImageGateDeferred("window_missing")
        if not active() or monotonic() >= until:
            raise RuntimeError("image delivery unavailable")
        if sender.worker_busy():
            raise ImageGateDeferred("worker_busy")
        paths = prepared if prepared is not None else await self._probe(
            max(0.01, until - monotonic()), wx_media.materialize_images, [source])
        if self.images_paused():
            raise ImageGateDeferred("manual_pause")
        if not paths or not active() or monotonic() >= until:
            raise RuntimeError("image unavailable or expired")
        try:
            sent, reason = await sender.run_worker(sender.send_images_with_recovery, until,
                                                   sender.root, chat, title, paths, sender.media_idle_sec,
                                                   guard=active)
        finally:
            sender.last[chat] = monotonic()
            self.health.changed.set()
        if not sent and reason in ("unconfirmed", "wx_media_unconfirmed"):
            raise wx_sender.MediaUnconfirmed()
        if not sent and self.images_paused():
            raise ImageGateDeferred("manual_pause")
        if not sent and reason in wx_desktop.IMAGE_GATE_REASONS:
            logging.info("微信图片已延迟 (%s)", reason)
            raise ImageGateDeferred(reason)
        if not sender.record_send_result(sent, f"图片投递失败 ({reason})"):
            raise RuntimeError("desktop image delivery failed")
        return paths

    def outbound_chain(self, action, params, key):
        if action not in FORWARD:
            return segments(params["message"], params.get("auto_escape") in (True, "true", "1"))
        chain = []
        for node in params["messages"]:
            if node["type"] != "node":
                raise ValueError("invalid forward node")
            data = node["data"]
            if "content" in data:
                content = segments(data["content"])
            else:
                mid = int(data["id"])
                event = self.event(mid)
                if event is None or self.event_peer(event) != key or mid in self.recalled_ids:
                    raise PermissionError
                content = event["message"]
            if chain:
                chain.extend(segments("\n\n", True))
            chain.extend(content)
        return chain

    def rate_check(self, now):
        while self.sends and self.sends[0] <= now - self.send_limits[-1][0]:
            self.sends.popleft()
        if any(sum(t > now - seconds for t in self.sends) >= limit
               for seconds, limit in self.send_limits):
            raise PermissionError

    def queue_send(self, request):
        key = send_target(request["action"], request["params"])
        return QueuedSend(request, monotonic(), self.inbound.get(key, float("-inf")),
                          self.private_generation.get(self.peer(*key), 0))

    async def send_action(self, request):
        queued = request if isinstance(request, QueuedSend) else None
        request = queued.request if queued else request
        echo = request.get("echo")
        started = queued.arrived if queued else monotonic()
        resume = None
        try:
            queued = queued or self.queue_send(request)
            key = send_target(request["action"], request["params"])
            peer_lock = self.peer_locks.setdefault(key, asyncio.Lock())
            if "wx_notice_deadline_mono" in request["params"] and (peer_lock.locked() or self.send_lock.locked()):
                raise SendDeferred("通知无法排队", "input_busy")
            async with peer_lock:
                while True:
                    try:
                        return await self.send_chain(queued, resume)
                    except wx_sender.RefocusBlocked as blocked:
                        if resume is None:
                            logging.info("微信文字等待重聚 reason=%s", blocked.code)
                            resume = blocked.window, blocked.code
        except SendDeferred as exc:
            reason = f"{resume[1]}: {exc.code}" if resume else exc.code
            logging.info("微信文字已放弃 reason=%s", reason)
            self.record_flow("out", "text", started, 1500, code=exc.code)
            return dict(response(echo, 1500, {}, reason), wording=reason)
        except PermissionError:
            result = response(echo, 1403, message="conversation, recall, window or rate policy")
        except (KeyError, TypeError, ValueError, OverflowError):
            result = response(echo, 1400, message="invalid parameters or missing message")
        except Exception as exc:
            logging.warning("微信投递失败，已跳过 (%s)", type(exc).__name__)
            result = response(echo, 1500, message="delivery failed")
        self.record_flow("out", "message", started, result["retcode"])
        return result

    def record_flow(self, direction, kind, started, result, **details):
        if self.dashboard is not None:
            self.dashboard.record(direction, kind, started, result, **details)

    def images_paused(self):
        return self.dashboard is not None and self.dashboard.pause_remaining() > 0

    async def _probe(self, timeout, check, *args, probe_key=None, **kwargs):
        # Cancelling a waiter does not stop a blocked native call.
        key = (check, args[0] if check == self.voice_status and args else probe_key)
        if key in self._probes:
            raise TimeoutError
        job = self._probes[key] = asyncio.create_task(asyncio.to_thread(check, *args, **kwargs))

        def finished(task):
            self._probes.pop(key, None)
            if not task.cancelled():
                task.exception()

        job.add_done_callback(finished)
        return await asyncio.wait_for(asyncio.shield(job), timeout)

    def business_status(self, alive=None):
        # Background snapshots run every 15 seconds even without an open dashboard.
        now = monotonic()
        snap = self.health.snapshot
        if alive is None:
            alive = (self.health.snapshot_at is not None and now - self.health.snapshot_at <= 20
                     and snap.get("wechat_alive") is True)
        online = bool(alive)
        poll_fresh = self.last_poll is not None and now - self.last_poll <= max(20, 3 * self.c.get("poll_interval_sec", 1))
        interrupted = not poll_fresh or getattr(self.reader, "receive_interrupted", None) is not False
        missing = getattr(self.reader, "missing_key_count", None)
        db_ok = (not interrupted and missing == 0 and getattr(self.reader, "last_decrypt_at", None) is not None
                 and getattr(self.reader, "db_readable", False) is True)
        return dict(online=online, good=online and db_ok, db_ok=db_ok,
                    receive_interrupted=interrupted, missing_key_count=missing)

    def voice_status(self, target=None):
        alive = None
        sender = self.sender
        if not isinstance(sender, Sender):
            ready, reason = False, "virtual_mic_unavailable"
        elif self.images_paused():
            ready, reason = False, "manual_pause"
        elif self.send_lock.locked() or (pending := sender.pending) and not pending.done() and monotonic() < sender.pending_until:
            ready, reason = False, "worker_busy"
        else:
            try:
                holders, family = account_pids(sender.root)
                alive = bool(holders)
                if target is not None:
                    _, title = target
                    # Keep this probe native. send_voice verifies the chat identity via UI Automation.
                    windows = wx_sender._native_chat_windows(family, {title}, chat_class=True) if holders and title else []
                    if len(windows) != 1 or windows[0][1] not in holders:
                        return dict(**self.business_status(alive), wx_voice_ready=False, wx_voice_gate_reason="window_missing")
                    family = {windows[0][1]}
                ready, reason = wx_desktop.status_voice(sender.media_idle_sec, family, self.c)
            except (OSError, RuntimeError, ValueError):
                if alive is None:
                    alive = False
                ready, reason = False, "virtual_mic_unavailable"
        return dict(**self.business_status(alive), wx_voice_ready=ready, wx_voice_gate_reason=reason)

    async def deliver_voice(self, chat, raw, until, guard):
        sender = self.sender
        if self.images_paused():
            raise VoiceGateDeferred("manual_pause")
        if not isinstance(sender, Sender):
            raise VoiceGateDeferred("virtual_mic_unavailable")
        if sender.worker_busy():
            raise VoiceGateDeferred("worker_busy")
        title = self.group_title(chat)
        if not title:
            raise VoiceGateDeferred("window_missing")

        # Worker callbacks cannot query the event loop's SQLite connection.
        # The generation guard invalidates the grant on revocation.
        if chat not in self.c["allowed_groups"] and self.private_status(chat) != "approved":
            raise VoiceGateDeferred("voice_interrupted")

        def active():
            return guard() and not self.images_paused() and self.group_title(chat) == title

        if not await sender.pace(chat, until):
            raise VoiceGateDeferred("voice_window_expiring")
        try:
            pcm, duration = await asyncio.wait_for(
                asyncio.to_thread(load_voice_pcm, raw, rate=48000, channels=2), 12)
        except TimeoutError as exc:
            raise VoiceGateDeferred("voice_source_unavailable") from exc
        timeout = min(75.0, max(25.0, duration + 18.0))
        if not active():
            raise VoiceGateDeferred("voice_interrupted")
        deadline = monotonic() + timeout
        if deadline > until:
            raise VoiceGateDeferred("voice_window_expiring")
        # Reserve time for the capsule, virtual-cable drain, release and database check.
        latest_start = deadline - duration - 8.0
        try:
            sent = await sender.run_worker(sender.send_voice_with_recovery, deadline, self.reader, chat, title,
                                           self.c["bot_wxid"], pcm,
                                           self.c,
                                           sender.media_idle_sec, latest_start,
                                           guard=active, timeout=timeout)
            if sent is not True:
                raise RuntimeError("voice outcome unknown")
            sender.record_send_result(True)
        finally:
            sender.last[chat] = monotonic()
            self.health.changed.set()

    @staticmethod
    def inbound_quote_summary(event):
        if not event or event["post_type"] == "message_sent":
            return ""
        sender = event["sender"]

        def summary(value, size):
            value = value[:512]
            value = re.sub(r"(?i)(?:https?://|www\.|data:|base64://)\S+|\S+@\S+|\[CQ:[^]]*\]", "…", value)
            value = re.sub(r"[\x00-\x1f「」\u202a-\u202e\u2066-\u2069]", " ", clean(value))
            return value.strip()[:size]

        name = summary(sender.get("card") or sender.get("nickname") or "", 12) or "对方"
        labels = {"image": "[图片]", "video": "[视频]", "record": "[语音]", "file": "[文件]", "forward": "[聊天记录]"}
        body = next((labels[s["type"]] for s in event["message"] if s["type"] in labels), "")
        if not body:
            body = next((s["data"]["text"] for s in event["message"] if s["type"] == "text"), "")
        body = summary(body, 32)
        return f"「回复 {name}：{body}」 " if body else ""

    async def _send_record(self, chat, source, record, guard, until, arrived, echo, alternative=""):
        """Only an explicit pre-send deferral can authorize a text replacement."""
        fallback = record["data"].get("wx_fallback_text")
        fallback = fallback.strip() if isinstance(fallback, str) and len(fallback) <= 4096 else ""
        try:
            if source.lower().startswith(("http://", "https://")):
                try:
                    audio = await self._probe(6, wx_media._download, source)
                except (OSError, ValueError, TimeoutError) as exc:
                    raise VoiceGateDeferred("voice_source_unavailable") from exc
                source = "base64://" + base64.b64encode(audio).decode("ascii")
            await self.deliver_voice(chat, voice_input(source), until, guard)
        except VoiceGateDeferred as exc:
            reason = str(exc)
            fallback = fallback or alternative
            if exc.allow_text_fallback and fallback and record["data"].get("wx_voice_fallback") is not False:
                logging.info("微信语音已避让 (%s)", reason)
                return None, fallback
            self.record_flow("out", "voice", arrived, 1500)
            if not exc.allow_text_fallback:
                logging.warning("微信语音发送结果待确认 (%s)", reason)
                return response(echo, 1500, {"wx_voice_deferred": reason}, "voice outcome unknown"), None
            logging.info("微信语音发送已跳过 (%s)", reason)
            return response(echo, 1500, {"wx_voice_deferred": reason}, "voice deferred"), None
        except (TimeoutError, OSError, RuntimeError):
            logging.warning("微信语音发送结果待确认")
            self.record_flow("out", "voice", arrived, 1500)
            return response(echo, 1500, message="voice outcome unknown"), None
        else:
            self.sends.append(monotonic())
            self.record_flow("out", "voice", arrived, 0)
        mid = self.message_id(time.time_ns())
        self.remember(self.message(mid, chat, self.c["bot_wxid"], int(time.time()), "[语音]",
                                   post_type="message_sent"))
        return response(echo, 0, {"message_id": mid}), None

    async def _delivery_plan(self, chat, kind, chain):
        def nickname(qq):
            user = self.ids.to_wxid("user", int(qq)) if qq.isascii() and qq.isdecimal() else None
            return self.reader.display_name(user, chat) if user and kind == "group" else None

        multiline = (all(item["type"] == "text" for item in chain)
                     and any("\n" in item["data"].get("text", "") for item in chain))
        # A busy desktop only vetoes the clipboard route for multiline text.
        if not multiline and any(self.c.get(key) for key in ("quiet_text_input", "quiet_text_fullscreen", "pause_on_lock")):
            if await asyncio.to_thread(wx_desktop.text_quiet, self.c):
                raise PermissionError
        idle, reason = True, "idle"
        if any(s["type"] in {"image", "file", "video"} for s in chain):
            try:
                idle, reason = await self._probe(5, wx_desktop.check_send_idle,
                    getattr(self.sender, "media_idle_sec", 30), self.sender.root, chat, self.group_title(chat))
            except TimeoutError:
                idle, reason = False, "idle_probe_timeout"
        paused = self.images_paused()
        planned_chain = [item for item in chain if item["type"] != "image"] if paused else chain
        blocked = "manual_pause" if paused else None if idle else reason
        return delivery_plan(planned_chain, idle, reason, nickname=nickname), blocked

    @asynccontextmanager
    async def _send_slot(self, resume, deadline, guard):
        if resume is None:
            async with self.send_lock:
                yield
            return

        def check():
            if monotonic() >= deadline:
                raise SendDeferred("全屏等待到期", "fullscreen_wait_expired")
            if self.images_paused():
                raise SendDeferred("已暂停", "manual_pause")
            if not guard():
                raise PermissionError

        errors = 0

        async def ready():
            nonlocal errors
            check()
            remaining = deadline - monotonic()
            timer = asyncio.timeout(min(1.0, remaining))
            try:
                async with timer:
                    status = await asyncio.to_thread(wx_sender.refocus_status, resume[0])
            except (TimeoutError, OSError) as exc:
                # Windows timers may fire one clock tick before monotonic() reaches the deadline.
                if timer.expired() and remaining <= 1.0:
                    raise SendDeferred("全屏等待到期", "fullscreen_wait_expired") from exc
                check()
                status = "foreground_check_error"
            check()
            errors = errors + 1 if status == "foreground_check_error" else 0
            if 0 < errors < 3:
                return False
            if status in ("fullscreen_window", "dnd"):
                return False
            if status:
                raise SendDeferred("重聚条件失效", status)
            return True

        while True:
            if await ready():
                try:
                    async with asyncio.timeout(min(REFOCUS_POLL, deadline - monotonic())):
                        await self.send_lock.acquire()
                except TimeoutError:
                    continue
                try:
                    if await ready():
                        yield
                        return
                finally:
                    self.send_lock.release()
            await asyncio.sleep(min(REFOCUS_POLL, max(0, deadline - monotonic())))

    async def send_chain(self, queued, resume=None):
        request, arrived, inbound, generation = queued
        action, params, echo = request["action"], request["params"], request.get("echo")
        key = kind, peer = send_target(action, params)
        chat = self.peer(*key)
        chain = self.outbound_chain(action, params, key) if chat is not None else segments(
            params.get("message", ""), params.get("auto_escape") in (True, "true", "1"))
        if not self.allowed_peer(*key):
            if any(s["type"] == "record" for s in chain):
                raise ValueError("unauthorized voice target")
            raise PermissionError
        forward_ids = tuple(int(node["data"]["id"]) for node in params["messages"]
                            if "content" not in node["data"]) if action in FORWARD else ()
        replies = [int(s["data"]["id"]) for s in chain if s["type"] == "reply"]
        if params.get("self_id") is not None and int(params["self_id"]) != self.c["bot_self_id"]:
            raise PermissionError
        replies = [mid for mid in replies if mid not in self.recalled_ids]
        attachments = [s for s in chain if s["type"] in {"file", "video"}]
        if len(attachments) > 4:
            raise ValueError("too many files")
        for item in attachments:
            source = item["data"].get("file") or item["data"].get("url")
            if not isinstance(source, str) or local_path(source).parent not in (ATTACHMENT_DIR, wx_media.DATA / "tmp/outbound_media"):
                raise ValueError("untrusted attachment")
        cron = params.get("wx_proactive_source") == "cron"
        if not cron:
            chain = [s for s in chain if s["type"] in {"text", "at", "reply", "face", "image", "record", "file", "video"}]
        pure_text = (action not in FORWARD and bool(chain)
                     and all(s["type"] in {"text", "at", "reply", "face"} for s in chain))
        records = [s for s in chain if s["type"] == "record"]
        source = (records[0]["data"].get("file") or records[0]["data"].get("url")) if records else None
        if records and (not isinstance(source, str)
                        or not (source.startswith("base64://") or source.lower().startswith("file://") or Path(source).is_absolute()
                                or cron and source.lower().startswith(("http://", "https://")))
                        or len(records) != 1 or action in FORWARD
                        or (kind == "group" and chat not in self.c["allowed_groups"])
                        or any(s["type"] not in {"record", "reply", "at", "text"} for s in chain)
                        or not cron and any(s["type"] == "text" and s["data"]["text"].strip() for s in chain)):
            raise ValueError("unsupported voice message")
        # Retired wire guards must never silently turn into unguarded sends.
        if params.get("wx_trigger_message_ids") or "wx_reply_part" in params:
            raise PermissionError
        if cron:
            text_types = {"text", "at"} if kind == "group" else {"text"}
            text_types.update({"image", "record", "file", "video"})
            for segment in chain:
                if segment["type"] == "image":
                    value = segment["data"].get("file")
                    if not isinstance(value, str) or not value.startswith("base64://"):
                        raise ValueError("use scheduled OneBot base64 media")
            if (action != f"send_{kind}_msg" or not chain
                    or any(s["type"] not in text_types for s in chain)
                    or (kind == "private" and chat not in self.c["owner_wxids"])):
                raise PermissionError

        def guard():
            return (self.private_generation.get(chat, 0) == generation
                    and (not (replies or forward_ids) or self.recalled_ids.isdisjoint((*replies, *forward_ids))))

        def text_guard():
            return guard() and not (self.c.get("pause_on_lock")
                                    and not wx_desktop.user32.GetForegroundWindow()
                                    and wx_desktop._desktop_locked(confirmed=True))

        window = self.c.get("reply_window_sec", 180)
        until = (arrived if cron else inbound) + window
        notice = "wx_notice_deadline_mono" in params
        if notice:
            deadline = params["wx_notice_deadline_mono"]
            if not pure_text or type(deadline) not in (int, float) or not 0 < deadline <= arrived + 8:
                raise ValueError("invalid notice deadline")
            until = min(until, deadline)
        wait_until = min(until, arrived + FULLSCREEN_WAIT)
        async with self._send_slot(resume, wait_until, guard):
            now = monotonic()
            if (now >= until or not guard() or not self.allowed_peer(*key)
                    or any((event := self.event(mid)) is not None and self.event_peer(event) != key for mid in replies)
                    or any((event := self.event(mid)) is None or self.event_peer(event) != key for mid in forward_ids)):
                raise PermissionError
            pending_mention = self.pending_mentions.get(key)
            if records:
                self.rate_check(now)
                alternative = "".join(s["data"]["text"] for s in chain if s["type"] == "text").strip()
                receipt, fallback = await self._send_record(chat, source, records[0], guard, until, arrived, echo, alternative)
                if receipt is not None:
                    if receipt["retcode"] == 0 and self.pending_mentions.get(key) == pending_mention:
                        self.pending_mentions.pop(key, None)
                    return receipt
                chain = [segments(fallback, True)[0] if item["type"] == "record" else item
                         for item in chain if item["type"] != "text"]
            strict_media = bool(attachments or cron and any(s["type"] == "image" for s in chain))
            try:
                plan, blocked = await self._delivery_plan(chat, kind, chain)
            except PermissionError:
                if strict_media:
                    return response(echo, 1500, {"wx_media_deferred": "quiet_mode"}, "input_busy")
                raise
            if strict_media and blocked:
                return response(echo, 1500, {"wx_media_deferred": blocked}, "input_busy")
            prepared_media = {}
            if strict_media:
                self.rate_check(monotonic())
                media = [item for item in plan if item["type"] in {"file", "video", "image"}]
                if len(media) > 4:
                    raise ValueError("too many attachments")
                for item in media:
                    source = item["data"].get("file") or item["data"].get("url")
                    timeout = min(5, until - monotonic())
                    if timeout <= 0 or not guard():
                        raise PermissionError
                    if item["type"] == "image":
                        paths = await self._probe(timeout, wx_media.materialize_images, [source])
                    else:
                        paths = await self._probe(timeout, wx_media.materialize_attachment,
                                                  local_path(source), item["type"], ATTACHMENT_DIR)
                    if not paths:
                        raise ValueError("unavailable media")
                    prepared_media[id(item)] = paths
                if len(plan) > 1 and (self.sender.worker_busy() or not await self.sender.run_worker(
                        self.sender.media_ready, until, chat, self.group_title(chat), guard=guard, timeout=5)):
                    return response(echo, 1500, {"wx_media_deferred": "editor_unavailable"}, "input_busy")
            mid, deferred, notice_key = None, None, None

            skipped_image = text_mid = None

            def defer(item, why):
                nonlocal deferred, notice_key, skipped_image
                skipped_image = why
                data = item["data"]
                if data.get("dsh_requested_image") is True and deferred is None:
                    turn = data.get("dsh_requested_image_turn")
                    if not isinstance(turn, str) or not turn or len(turn) > 128:
                        turn = replies[0] if replies else inbound
                    deferred, notice_key = why, (key, turn)

            async def send_part(item):
                if resume:
                    if monotonic() >= wait_until:
                        raise SendDeferred("全屏等待到期", "fullscreen_wait_expired")
                    if self.images_paused():
                        raise SendDeferred("已暂停", "manual_pause")
                if not guard() or monotonic() >= until:
                    raise PermissionError
                if mid is None and not records:
                    self.rate_check(monotonic())
                deadline = min(until, monotonic() + 30)
                if item["type"] in {"image", "video", "file"}:
                    data = item["data"]
                    options = dict(prepared=prepared_media[id(item)]) if strict_media else {}
                    paths = await self.deliver_images(chat, data.get("file") or data["url"], deadline, guard, **options)
                    text = ""
                    if item["type"] != "image":
                        paths = None
                        text = "[视频]" if item["type"] == "video" else "[文件]"
                else:
                    text, paths = item["data"]["text"], None
                    real_sender = isinstance(self.sender, Sender)
                    send = self.sender.send_locked if real_sender else self.sender.send
                    title = (lambda: self.group_title(chat)) if real_sender else self.group_title(chat)
                    options = {}
                    active = guard if "\n" in text else text_guard
                    if real_sender and pure_text:
                        options["allow_wait"] = mid is None and not notice
                        if resume:
                            deadline = min(deadline, wait_until)
                            active = lambda: not self.images_paused() and text_guard()
                            options.update(resume=resume[0], wait_until=wait_until)
                    sent = await send(chat, title, text, deadline, sanitized=True, guard=active, **options)
                    self.health.changed.set()
                    if not sent:
                        if real_sender and self.sender.last_deferral:
                            raise SendDeferred(self.sender.last_error, self.sender.last_deferral)
                        raise RuntimeError("desktop delivery failed")
                if mid is None:
                    self.sends.append(monotonic())
                if pending_mention is not None and self.pending_mentions.get(key) == pending_mention:
                    self.pending_mentions.pop(key, None)
                message_id = self.message_id(time.time_ns())
                self.remember(self.message(message_id, chat, self.c["bot_wxid"], int(time.time()),
                                           text, post_type="message_sent", image=paths))
                return message_id

            if blocked:
                for item in chain:
                    if item["type"] == "image":
                        defer(item, blocked)
            failure = unconfirmed = None
            media_failed = False
            delivered = []
            for position, item in enumerate(plan):
                try:
                    mid = await send_part(item)
                    delivered.append(position)
                    if item["type"] == "text":
                        text_mid = mid
                except ImageGateDeferred as exc:
                    if strict_media:
                        data = {"wx_media_deferred": str(exc)}
                        if (text_mid is not None and item["type"] == "image"
                                and all(part["type"] == "image" for part in plan[position + 1:])):
                            skipped_image = str(exc)
                            break
                        if mid is not None:
                            data["message_id"] = mid
                        return response(echo, 1500, data, "input_busy")
                    defer(item, str(exc))
                except wx_sender.RefocusBlocked as exc:
                    if mid is None:
                        raise  # Only untouched text may release the send lock to wait.
                    failure = exc
                    break
                except wx_sender.MediaUnconfirmed as exc:
                    unconfirmed = exc
                    uncertain_index = position
                    skipped_image = "delivery_unknown"
                    if mid is None:
                        self.sends.append(monotonic())
                    logging.warning("wx_media_unconfirmed 提交后未确认，禁止重发 elapsed_ms=%d last_error=%s",
                                    exc.elapsed_ms, exc.last_error)
                    break
                except (PermissionError, RuntimeError, OSError, TimeoutError, ValueError) as exc:
                    media_failed = item["type"] == "image" and not isinstance(exc, PermissionError)
                    if (text_mid is not None and item["type"] == "image"
                            and not isinstance(exc, PermissionError)
                            and all(part["type"] == "image" for part in plan[position + 1:])):
                        skipped_image = "delivery_failed"
                    else:
                        failure = exc
                    break
            if failure is None and unconfirmed is None and notice_key is not None and notice_key not in self.image_notices:
                self.image_notices[notice_key] = None
                if len(self.image_notices) > CACHE_LIMIT:
                    self.image_notices.popitem(last=False)
                text = {"screen_locked": "处于锁屏状态，图片暂未发送，解锁后可让我重发",
                        "manual_pause": "已暂停发图，稍后可让我重发"}.get(
                            deferred, "当前忙碌，图片暂未发送，稍后可让我重发")
                try:
                    mid = await send_part(segments(f"（电脑{text}）", True)[0])
                except (PermissionError, RuntimeError, OSError, TimeoutError) as exc:
                    logging.warning("Requested image notice failed reason=%s error=%s", deferred, type(exc).__name__)
            data = {"message_id": mid} if mid is not None else {}
            if deferred is not None:
                data["dsh_requested_image_deferred"] = deferred
            code = 0
            if media_failed:
                data["wx_media_failed"] = True
            if skipped_image is not None:
                if unconfirmed is not None:
                    data.update(wx_media_unconfirmed=True, confirm_ms=unconfirmed.elapsed_ms,
                                wx_partial_delivery=bool(delivered),
                                segments={"sent": delivered, "unconfirmed": [uncertain_index],
                                          "unsent": [i for i in range(len(plan))
                                                     if i != uncertain_index and i not in delivered]},
                                last_error=unconfirmed.last_error)
                    if any(plan[i]["type"] == "text" for i in data["segments"]["unsent"]):
                        code = 1500
                elif not media_failed:
                    data["wx_media_deferred"] = skipped_image
                if text_mid is not None:
                    data.update(message_id=text_mid, wx_partial_delivery=True)
                    logging.warning("微信正文已送达，图片延迟或未确认 reason=%s", skipped_image)
                else:
                    code = 1500
            if failure is not None or mid is None:
                code = 1403 if isinstance(failure, PermissionError) else 1500
            deferred_code = failure.code if isinstance(failure, SendDeferred) else None
            if pure_text and failure is not None and mid is not None:
                # A failed OneBot receipt would discard already confirmed text upstream.
                code = 0
                deferred_code = deferred_code or "delivery_failed"
                uncertain = [] if isinstance(failure, (SendDeferred, PermissionError)) else [position]
                data.update(wx_partial_delivery=True, segments={
                    "sent": delivered, "unconfirmed": uncertain,
                    "unsent": list(range(position + len(uncertain), len(plan)))})
                logging.warning("微信文字部分送达，停止后续分段，不重放 sent=%d total=%d reason=%s",
                                len(delivered), len(plan), deferred_code)
            elif resume and code:
                logging.info("微信文字已放弃 reason=%s: %s", resume[1], deferred_code or "delivery_failed")
            elif resume:
                deferred_code = resume[1]
                logging.info("微信文字等待后已发出 reason=%s", deferred_code)
            if self.dashboard is not None:
                flow_kind = ("forward" if action in FORWARD else
                             "image" if any(segment["type"] == "image" for segment in chain) else "text")
                self.record_flow("out", flow_kind, arrived, code,
                                 code="wx_media_unconfirmed" if unconfirmed else "wx_media_failed" if media_failed else deferred_code,
                                 confirm_ms=unconfirmed.elapsed_ms if unconfirmed else 0,
                                 last_error=unconfirmed.last_error if unconfirmed else None)
            if code:
                message = ("wx_media_unconfirmed" if unconfirmed else
                           "input_busy" if skipped_image is not None else "delivery failed")
                if deferred_code:
                    message = f"wechat desktop deferred: {deferred_code}" if mid is None else deferred_code
                    return dict(response(echo, code, data, message), wording=message)
                return response(echo, code, data, message)
            if data.get("wx_partial_delivery") and pure_text:
                return dict(response(echo, 0, data), wording=f"partial: {deferred_code}")
            if resume:
                return dict(response(echo, 0, data), wording=f"{resume[1]}: resumed")
            return response(echo, 0, data)

    async def deliver(self, ws, queue):
        async def reply(request):
            await ws.send_json(await self.send_action(request))

        def finished(task):
            self.delivering -= 1
            queue.task_done()

        # All pending replies belong to this connection and are cancelled with it.
        try:
            async with asyncio.TaskGroup() as tasks:
                while True:
                    request = await queue.get()
                    operation = reply(request)
                    try:
                        task = tasks.create_task(operation)
                    except BaseException:
                        operation.close()
                        queue.task_done()
                        raise
                    self.delivering += 1
                    task.add_done_callback(finished)
        except ExceptionGroup as exc:
            raise exc.exceptions[0] from exc
        finally:
            self.delivering = 0

    async def heartbeat(self, ws, interval=15):
        while True:
            await asyncio.sleep(interval)
            await asyncio.wait_for(ws.send_json(dict(time=int(time.time()), self_id=self.c["bot_self_id"],
                post_type="meta_event", meta_event_type="heartbeat", interval=round(interval * 1000),
                status=self.business_status())), 5)

    async def connect(self):
        me = self.c["bot_self_id"]
        headers = {"Authorization": "Bearer " + self.c["ws_token"], "X-Self-ID": str(me), "X-Client-Role": "Universal"}
        delay = 1
        connected_before = False
        async with ClientSession(headers=headers) as session:
            while True:
                self.ws_attempts += 1
                try:
                    async with session.ws_connect(self.c["ws_url"], heartbeat=25,
                                                  max_msg_size=WS_MAX_MSG_SIZE) as ws:
                        delay = 1
                        await ws.send_json(dict(time=int(time.time()), self_id=me, post_type="meta_event",
                                                meta_event_type="lifecycle", sub_type="connect"))
                        logging.info("已连接 AstrBot OneBot 端点")
                        self.ws = ws
                        self.ws_reconnects += connected_before
                        connected_before = True
                        self.health.changed.set()
                        queue = self.send_queue = asyncio.Queue(maxsize=64)
                        receiver = asyncio.create_task(self.receive(ws, queue))
                        delivery = asyncio.create_task(self.deliver(ws, queue))
                        heartbeat = asyncio.create_task(self.heartbeat(ws))
                        tasks = (receiver, delivery, heartbeat)
                        try:
                            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                task.result()
                            self.last_reason = "ws_closed" if ws.close_code in (1000, 1001) else "ws_interrupted"
                            logging.warning("OneBot WebSocket 已断开 (%s)", self.last_reason)
                        finally:
                            self.ws = self.send_queue = None
                            abandoned = queue.qsize() + self.delivering
                            if abandoned:
                                logging.warning("连接结束，放弃 %d 个排队或处理中请求，不跨连接重放", abandoned)
                            self.health.changed.set()
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                except (ClientError, OSError, TimeoutError, RuntimeError) as exc:
                    self.last_reason = ("ws_timeout" if isinstance(exc, TimeoutError) else
                                        "ws_handshake" if isinstance(exc, ClientError) else "ws_transport")
                    logging.warning("OneBot WebSocket 已断开 (%s)", type(exc).__name__)
                self.backoff_until = monotonic() + delay
                await asyncio.sleep(delay)
                delay = min(15, delay * 2)

    def status_probe(self, titles, threshold):
        if self.dashboard is not None and self.dashboard.watching():
            account = account_pids(self.sender.root)
            alive, windows, pids = status_windows(self.sender.root, titles, include_pids=True, account=account)
            family = account[1] if alive else ()
            virtual_mic, voice_reason = virtual_mic_status(family, self.c)
            input_status = wx_desktop.status_input(threshold, include_gate_reason=True)
            locked = wx_desktop._desktop_locked()
            visible_chat = any(found == [True] for found in windows.values())
            if virtual_mic:
                voice_reason = ("screen_locked" if locked else "window_missing" if not visible_chat else
                                input_status["media_gate_reason"])
            return {"wechat_alive": alive, "account_pids": pids, "screen_locked": locked,
                    "virtual_mic": virtual_mic, "wx_voice_gate_reason": voice_reason,
                    "can_send_voice": virtual_mic and not locked and visible_chat and input_status["can_send_media"],
                    **input_status}, windows
        wechat_alive, windows = status_windows(self.sender.root, titles)
        return {"wechat_alive": wechat_alive, **wx_desktop.status_input(threshold)}, windows

    async def dashboard_selfcheck(self):
        from dashboard_data import selfcheck
        return await selfcheck(self)

    async def run(self):
        try:
            wx_desktop.start_input_monitor()
            await asyncio.to_thread(self.reader.poll, contacts_only=True)
            async with serve_dashboard(self), asyncio.TaskGroup() as tasks:
                tasks.create_task(self.poll())
                tasks.create_task(self.system_delivery())
                tasks.create_task(self.connect())
                tasks.create_task(self.health.run(self, self.status_probe))
        finally:
            wx_desktop.stop_input_monitor()
            jobs = [*self.voice_jobs.values(), *self.read_tasks.values(), *self._probes.values()]
            for job in jobs:
                job.cancel()
            for worker in self.read_workers.values():
                worker.shutdown(wait=False, cancel_futures=True)
            if stop := getattr(self.reader, "video_stop", None):
                stop.set()
            if pool := getattr(self.reader, "group_media_pool", None):
                pool.shutdown(wait=False, cancel_futures=True)
            await asyncio.gather(*jobs, return_exceptions=True)
            self.read_tasks.clear()
            self.voice_jobs.clear()
            self._probes.clear()


async def run_configured(config):
    try:
        root = db_root(config["bot_wxid"], config)
    except RuntimeError:
        if config.get("dashboard", {}).get("enabled") is not True:
            raise
        from types import SimpleNamespace
        setup = SimpleNamespace(c=config, dashboard=DashboardState(), health=StatusExporter(), reader=None, ids=None,
                                dashboard_selfcheck=lambda: {"setup": {"state": "warn", "code": "account_missing",
                                    "advice": "请先绑定已登录的微信账号，再重启微信桥。", "checked_at": int(time.time())}})
        logging.info("微信数据库待绑定，本地控制台已进入配置模式")
        async with serve_dashboard(setup):
            await asyncio.Event().wait()
        return
    state_dir = DATA
    if config.get("legacy_state_account", config["bot_wxid"]) != config["bot_wxid"]:
        name = hashlib.sha256(config["bot_wxid"].encode()).hexdigest()
        state_dir = DATA / "accounts" / name
        state_dir.mkdir(parents=True, exist_ok=True)
    ids = IdMap(state_dir / "bridge_state.sqlite3", config)
    try:
        await Bridge(config, ids, Reader(root, config, cursor_path=state_dir / "reader-cursors.json"),
                     Sender(root, config["min_send_interval_sec"], media_idle_sec=config.get("media_idle_sec", 120))).run()
    finally:
        ids.db.close()


async def run_until_stopped(config):
    import win32event
    event = win32event.CreateEvent(None, True, False, rf"Local\WeChatBridge.Stop.{os.getpid()}")
    task = asyncio.create_task(run_configured(config))
    try:
        while not task.done():
            if win32event.WaitForSingleObject(event, 0) == win32event.WAIT_OBJECT_0:
                logging.info("收到停止请求，正在关闭连接")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return
            await asyncio.wait({task}, timeout=0.25)
        await task
    finally:
        event.Close()


if __name__ == "__main__":
    with startup() as config:
        asyncio.run(run_until_stopped(config))
