"""Read bounded, conversation-scoped history from independent snapshots."""

from contextlib import contextmanager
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
    from contextlib import ExitStack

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
        yield db if available else None, table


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


def summarize(row, names):
    from wx_crypto.message_content import decode_text, xml_node
    from wx_crypto.app_metadata import finder_card, finder_details

    _, _, created, sender, kind, body, compressed = row
    if not isinstance(kind, int):
        return None
    nickname = names.get(sender)
    name = clean(nickname)[:64] if nickname and nickname != sender else ""
    if kind & 0xFFFFFFFF == 34:
        return created, name or "群友", "[语音消息]"
    if kind & 0xFFFFFFFF not in (1, 49):
        return None
    payloads = [(decode_text(x) or "") for x in (body, compressed)]
    prefix = re.compile(r"^[^\s:<>&]{1,128}:\r?\n")
    if kind & 0xFFFFFFFF == 49:
        app = next((node for payload in payloads if (node := xml_node(prefix.sub("", payload), "appmsg")) is not None), None)
        if app is None:
            return None
        feed = app.find("finderFeed")
        text = finder_card(finder_details(feed)) if feed is not None else " ".join(
            filter(None, [app.findtext("title"), app.findtext("des")]))
    else:
        text = prefix.sub("", next(filter(None, payloads), ""))
    return created, name or "群友", text


def group_history(reader, group, hours, limit, keyword=None, *, now=None):
    from wx_crypto.reader_snapshot import read_keys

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

    def collect(windows, cap, target, match=False, ascending=False):
        for shard in shards:
            with group_table(reader, group, shard, keys) as (db, table):
                if db is None:
                    continue
                for low, high, anchor in windows:
                    for row in rows(db, table, low, high, cap, ascending, anchor):
                        key = ("server", row[0]) if row[0] else (shard, row[1])
                        if key in target:
                            continue
                        entry = summarize(row, names)
                        if entry is None:
                            continue
                        stamp, name, raw = entry
                        matched = bool(needle and needle in raw.casefold())
                        if match and not matched:
                            continue
                        if text := clean(raw)[:1000]:
                            target[key] = (stamp, row[1], shard, name, text, matched)

    if needle:
        collect([(start, end, None)], 12_000, hits, match=True)
        anchors = sorted(hits.values(), reverse=True)[:min(5, max(1, limit // 3))]
        if not anchors:
            return "所选时间内未找到该关键词。"
        # Read outward on both sides; busy later discussions must not displace earlier neighbors.
        cap = min(limit * 5, 500)
        collect([(max(start, a[0] - 1200), a[0], a[:2]) for a in anchors], cap, found)
        collect([(a[0], min(end, a[0] + 1200), a[:2]) for a in anchors], cap, found, ascending=True)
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
        collect([(start, end, None)], limit * 5, found)
        chosen = sorted(found.values(), reverse=True)[:limit]
    lines = []
    for stamp, _, _, name, body, matched in sorted(chosen):
        tag = "【命中】" if matched else ""
        lines.append(f"{datetime.fromtimestamp(stamp):%m-%d %H:%M} {name}：{tag}{body}")
    return "\n".join(lines)[:10000] or "所选时间内暂无可读的群消息。"
