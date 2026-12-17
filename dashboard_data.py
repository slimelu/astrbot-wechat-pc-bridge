"""Read-only views of account folders, contact indexes and a sanitized log tail."""
from datetime import datetime
import hashlib
import re
from pathlib import Path
import runtime
from wx_crypto.reader_snapshot import CONTACT
from wx_crypto.sqlcipher_snapshot import PAGE_SIZE, decrypt_page

SHARDS = ("message/message_0.db", CONTACT, "message/media_0.db")


def probe_shard(path, key):
    try:
        with path.open("rb") as stream:
            page = stream.read(PAGE_SIZE)
    except OSError:
        return {"readable": False, "matched": False}
    try:
        decrypt_page(page, bytes.fromhex(key), 1)
        matched = True
    except (ValueError, TypeError):
        matched = False
    return {"readable": len(page) == PAGE_SIZE, "matched": matched}


def accounts(config, reader=None, *, for_binding=False):
    from wx_sender import account_pids, _weixin_parents
    try:
        keys = reader.refresh_keys() if reader else {}
    except (ValueError, KeyError, OSError, RuntimeError):
        keys = {}
    rows = []
    parents = _weixin_parents()
    for folder in runtime.account_folders(config.get("xwechat_files_dir")):
        root = folder / "db_storage"
        bot = runtime.folder_account(folder.name)
        shards = {Path(name).name: probe_shard(root / name, keys.get(name)) for name in SHARDS}
        label = "••••" + bot[-4:]
        required = [shards[Path(name).name] for name in (SHARDS[0], CONTACT)]
        selector = hashlib.sha256(str(folder).casefold().encode()).hexdigest()
        row = {"id": selector, "label": label,
               "nickname": "", "data_dir": "…/db_storage", "db_ok": all(s["readable"] for s in required),
               "key_ok": all(s["matched"] for s in required), "active": bot == config.get("bot_wxid"),
               "last_seen": None, "folder": folder.name, "account": bot, "running": bool(account_pids(root, parents=parents)[0]), "shards": shards,
               "selector": selector,
               "location": ("文档" if folder.parent == Path.home() / "Documents/xwechat_files" else "本机数据目录")}
        if for_binding:
            row["parent"] = str(folder.parent)
        rows.append(row)
    pids = sorted(parents)
    return {"weixin_running": bool(pids), "pids": pids, "processes": len(pids), "items": rows}


def contacts(bridge, query, page, kind="all", limit=30):
    reader = bridge.reader
    names, notes, nicks = reader.names, reader.remarks, reader.nicknames
    q = query.casefold().strip()
    start = (page - 1) * limit
    total, rows = 0, []
    for peer in sorted(names.keys() | notes.keys() | nicks.keys()):
        peer_type = "group" if peer.endswith("@chatroom") else "private"
        if kind not in ("all", peer_type):
            continue
        item = {"type": peer_type, "id": peer, "name": names.get(peer, ""), "remark": notes.get(peer, ""),
                "nickname": nicks.get(peer, "")}
        if not q or any(q in field.casefold() for field in item.values()):
            if start <= total < start + limit:
                rows.append(item)
            total += 1
    return {"items": rows, "total": total, "available": bool(names or notes or nicks)}


_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),([0-9]{3}) (INFO|WARNING|ERROR|CRITICAL) (.*)$")


def log_summary(message):
    from wx_history import clean
    if re.search(r"[<>]|(?:https?|file)://|[A-Z]:[\\/]|(?:token|secret|cookie|key|authorization|password|密码|密钥|令牌)\b",
                 message, re.I):
        return "敏感日志已隐藏"
    message = re.sub(r"(?i)wxid_[\w.-]+|[\w.-]+@(?:openim|chatroom|[\w.-]+\.\w+)|[A-Za-z0-9_-]{24,}|\d{5,}",
                     "[标识]", message)
    return clean(message)[:160] or "桥接运行记录"


def logs(path, level):
    from status_exporter import alert_label
    labels = {"WeChatBridge 已启动": "桥接启动", "已连接 AstrBot OneBot 端点": "OneBot 已连接"}
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 65536))
            if size > 65536:
                stream.readline(65536)
            lines = stream.read(65536).decode("utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    previous = 0
    for line in lines:
        match = _LOG_LINE.match(line)
        if match:
            at, millis, severity, msg = match.groups()
            try:
                stamp = datetime.fromisoformat(at).timestamp()
            except (OSError, OverflowError, ValueError):
                continue
            previous = max(previous + 1, (int(stamp) * 1000 + int(millis)) * 1024)
            severity = {"WARNING": "WARN", "CRITICAL": "ERROR"}.get(severity, severity)
            if not level or severity == level:
                label = alert_label(msg) or labels.get(msg) or log_summary(msg)
                rows.append({"at": stamp, "seq": previous, "level": severity, "message": label, "msg": label})
    return rows[-100:]


def media_health(reader, executable):
    root = getattr(reader, "root", None)
    import subprocess
    try:
        keys = reader.refresh_keys() if reader else {}
    except (ValueError, KeyError, RuntimeError, OSError):
        keys = {}
    shards = {Path(name).name: probe_shard(root / name, keys.get(name)) for name in SHARDS} if root else {}

    def supports(option, codec):
        listing = subprocess.run([executable, "-hide_banner", option], capture_output=True,
            stdin=subprocess.DEVNULL, timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)
        return listing.returncode == 0 and any(len(line.split()) >= 2 and line.split()[1] == codec
                                               for line in listing.stdout.splitlines())
    try:
        wxgf = bool(executable and supports("-decoders", b"hevc") and supports("-encoders", b"png"))
    except (OSError, subprocess.TimeoutExpired):
        wxgf = False
    return {"shards": shards, "voice": shards.get("media_0.db", {}).get("matched", False), "wxgf": wxgf}


def windows(config, reader):
    from wx_sender import status_windows
    from status_exporter import describe_windows
    targets = []
    private = [p for p in config.get("allowed_private_wxids", ()) if p not in config["owner_wxids"]]
    peers_in_order = []
    for kind, peers in (("主人", config["owner_wxids"]), ("授权群", config["allowed_groups"]), ("好友", private)):
        for peer in peers:
            peers_in_order.append(peer)
            title = reader.unique_title(peer)
            targets.append((kind + " · " + (reader.names.get(peer) or peer), kind, title if title != peer else None))
    _, matches = status_windows(reader.root, {title for _, _, title in targets if title})
    rows = describe_windows(targets, matches, config.get("media_idle_sec", 120))
    for row, peer in zip(rows, peers_in_order):
        row["id"] = peer
    return {"fresh": True, "items": rows}
