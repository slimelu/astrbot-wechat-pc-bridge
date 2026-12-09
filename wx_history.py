"""Read bounded, conversation-scoped history from independent snapshots."""

from contextlib import ExitStack, contextmanager
from datetime import datetime
import hashlib
import re
import sqlite3
import time


def clean(text):
    text = re.sub(r'(?:(?:https?:)?//)[^\s<>"\]\)]+', lambda m: "[链接]" if len(m[0]) > 70
                  or re.search(r"(?:qpic|qlogo|weixin|wxapp|wechat)", m[0], re.I) else m[0], text)
    text = re.sub(r"(?i)(?<![A-Za-z0-9_])(?:wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]+@chatroom)(?![A-Za-z0-9_])", "[微信标识]", text)
    text = re.sub(r"(?<![0-9])[0-9]{7,}(?![0-9])", "[数字标识]", text)
    text = re.sub(r"(?i)(?:[A-Z]:[\\/]|file://)[^\r\n<>\"|]+", "[本机路径]", text)
    text = re.sub(r"(?i)(?:bearer\s+|(?:token|api[_ -]?key|password|密码|密钥)\s*[:=：]\s*)[^\s,;，；]+",
                  "[凭据]", text)
    return " ".join(text.split())


@contextmanager
def group_table(reader, group, name, keys):
    from wx_crypto.reader_snapshot import fingerprint, snapshot

    table = "Msg_" + hashlib.md5(group.encode(), usedforsecurity=False).hexdigest()
    with ExitStack() as opened:
        for attempt in range(2):
            try:
                stamp = tuple(fingerprint(reader.root / (name + suffix)) for suffix in ("", "-wal"))
                db = opened.enter_context(snapshot(reader.root, name, keys, stamp))
                break
            except ValueError as exc:
                if str(exc) != "snapshot_changed" or attempt:
                    raise RuntimeError("history_snapshot_unavailable") from exc
        available = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()
        if available:
            yield db, table
            return
    yield None, table


def quoted_document(reader, chat, server):
    from wx_crypto.app_metadata import document_metadata
    from wx_crypto.reader_snapshot import read_keys

    keys = read_keys()
    for name in reader.shards():
        if name not in keys:
            continue
        with group_table(reader, chat, name, keys) as (db, table):
            if db is None:
                continue
            row = db.execute(f'''SELECT m.create_time,n.user_name,m.local_type,m.message_content,m.compress_content
                FROM {table} m LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
                WHERE m.server_id=? AND m.local_type & 4294967295=49 LIMIT 1''', (server,)).fetchone()
            if row:
                return document_metadata(row[1], row[0], row[2] >> 32, *row[3:])
    return None


def rows(db, table, start, end, cap, ascending=False, anchor=None):
    order = "ASC" if ascending else "DESC"
    boundary = ""
    params = [start, end]
    if anchor is not None:
        comparison = ">=" if ascending else "<="
        boundary = f"AND (m.create_time,m.local_id) {comparison} (?,?)"
        params.extend(anchor)
    return db.execute(f"""SELECT m.server_id,m.local_id,m.create_time,n.user_name,
        m.local_type,m.message_content,m.compress_content FROM {table} m
        LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
        WHERE m.create_time BETWEEN ? AND ? {boundary}
        ORDER BY m.create_time {order},m.local_id {order} LIMIT ?""", (*params, cap))


def summarize(row, names, reply_lookup=None):
    from wx_crypto.message_content import Payloads
    from wx_crypto.app_metadata import finder_card, finder_details, xml_int
    from wx_reader import QUOTED_MEDIA, location_text, voice_text

    _, _, created, sender, kind, body, compressed = row
    if not isinstance(kind, int):
        return None
    nickname = names.get(sender)
    name = (clean(nickname)[:64] if nickname and nickname != sender else "") or "群友"
    base = kind & 0xFFFFFFFF
    if base in (3, 43, 47):
        return created, name, QUOTED_MEDIA[base]
    if base not in (1, 34, 48, 49):
        return None
    parsed = Payloads(body, compressed, sender=sender)
    if base == 34:
        return created, name, voice_text(parsed)
    if base == 48:
        return created, name, location_text(parsed.texts)
    if base == 49:
        app = parsed.node("appmsg")
        if app is None:
            return (created, name, "[文件]") if kind >> 32 == 6 else None
        app_type = xml_int(app, "type") or kind >> 32
        if app_type == 6:
            return created, name, "[文件]"
        feed = app.find("finderFeed")
        text = finder_card(finder_details(feed)) if feed is not None else " ".join(
            filter(None, [app.findtext("title"), app.findtext("des")]))
        if app_type == 57 and reply_lookup is not None and (ref := app.find("refermsg")) is not None:
            server = xml_int(ref, "svrid")
            if 0 < server <= 0x7FFFFFFFFFFFFFFF and (original := reply_lookup(server)):
                if (entry := summarize(original, names)) and (summary := " ".join(entry[2].split())[:40]):
                    text = f"{text} (回复: {summary})".lstrip()
    else:
        text = next(filter(None, parsed.texts), "")
    return created, name, text


def group_history(reader, group, hours, limit, keyword=None, *, now=None):
    from wx_crypto.reader_snapshot import read_keys
    from wx_reader import is_recall

    if not group or not group.endswith("@chatroom") or group not in reader.config["allowed_groups"]:
        return "只能查询当前获准的微信群历史。"
    if (type(hours) is not int or type(limit) is not int or not 1 <= hours <= 72
            or not 1 <= limit <= 100 or keyword is not None and (not isinstance(keyword, str) or len(keyword) > 80)):
        return "查询范围为 1–72 小时、1–100 条，关键词最多 80 字。"
    end = int(time.time() if now is None else now)
    start = end - hours * 3600
    needle = (keyword or "").strip().casefold()
    keys = read_keys()
    shards = [shard for shard in reader.shards() if shard in keys]
    names = dict(reader.nicknames)
    names.update({member: card for (chat, member), card in reader.cards.copy().items() if chat == group and card})
    found = {}
    hits = {}

    def lookup(server, sources):
        first = None
        for _, db, table in sources:
            row = db.execute(f"""SELECT m.server_id,m.local_id,m.create_time,n.user_name,
                m.local_type,m.message_content,m.compress_content FROM {table} m
                LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
                WHERE m.server_id=? ORDER BY m.local_id DESC LIMIT 1""", (server,)).fetchone()
            if row is None:
                continue
            if row[4] == 10000 and is_recall(*row[5:]):
                return None
            if first is None:
                first = row
        return first

    def collect(source, windows, cap, target, match=False, ascending=False, *, sources=None):
        shard, db, table = source
        def reply_lookup(server):
            return lookup(server, sources if sources is not None else (source,))

        for low, high, anchor in windows:
            for row in rows(db, table, low, high, cap, ascending, anchor):
                key = ("server", row[0]) if row[0] else (shard, row[1])
                if key in target:
                    continue
                entry = summarize(row, names, reply_lookup)
                if entry is None:
                    continue
                stamp, name, raw = entry
                matched = bool(needle and needle in raw.casefold())
                if match and not matched:
                    continue
                if text := clean(raw)[:1000]:
                    target[key] = (stamp, row[1], shard, name, text, matched)

    if needle:
        with ExitStack() as opened:
            snapshots = []
            for shard in shards:
                db, table = opened.enter_context(group_table(reader, group, shard, keys))
                if db is not None:
                    snapshots.append((shard, db, table))
            for source in snapshots:
                collect(source, [(start, end, None)], 12_000, hits, match=True, sources=snapshots)
            anchors = sorted(hits.values(), reverse=True)[:min(5, max(1, limit // 3))]
            if not anchors:
                return "所选时间内未找到该关键词。"
            # Use the same snapshots for both windows around each global anchor.
            cap = min(limit * 5, 500)
            before_windows = [(max(start, a[0] - 1200), a[0], a[:2]) for a in anchors]
            after_windows = [(a[0], min(end, a[0] + 1200), a[:2]) for a in anchors]
            for source in snapshots:
                collect(source, before_windows, cap, found, sources=snapshots)
            for source in snapshots:
                collect(source, after_windows, cap, found, ascending=True, sources=snapshots)
        chosen = list(anchors)
        candidates = sorted(set(found.values()) - set(chosen))
        for anchor in anchors:
            before = next((item for item in reversed(candidates) if item[:3] < anchor[:3]), None)
            after = next((item for item in candidates if item[:3] > anchor[:3]), None)
            for item in (before, after):
                if len(chosen) < limit and item and item not in chosen:
                    chosen.append(item)
        remaining = sorted((item for item in candidates if item not in chosen),
                           key=lambda item: min(abs(item[0] - anchor[0]) for anchor in anchors))
        chosen.extend(remaining[:limit - len(chosen)])
    else:
        for shard in shards:
            with group_table(reader, group, shard, keys) as (db, table):
                if db is not None:
                    collect((shard, db, table), [(start, end, None)], limit * 5, found)
        chosen = sorted(found.values(), reverse=True)[:limit]
    lines = []
    for stamp, _, _, name, body, matched in sorted(chosen):
        tag = "【命中】" if matched else ""
        lines.append(f"{datetime.fromtimestamp(stamp):%m-%d %H:%M} {name}：{tag}{body}")
    return "\n".join(lines)[:10000] or "所选时间内暂无可读的群消息。"
