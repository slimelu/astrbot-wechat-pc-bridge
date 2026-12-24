"""Read-only views of account folders, contact indexes and a sanitized log tail."""
from datetime import datetime
import asyncio
from collections import deque
import logging
import subprocess
import time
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


DISCONNECT = {"ws_timeout": "连接超时", "ws_closed": "连接已关闭", "ws_interrupted": "连接意外中断",
              "ws_handshake": "握手失败", "ws_transport": "网络连接失败"}
REASONS = {"idle": "就绪", "manual_pause": "手动暂停", "screen_locked": "已锁屏", "input_active": "正在操作电脑",
           "virtual_mic_unbound": "虚拟麦未绑定", "virtual_mic_unavailable": "虚拟麦不可用",
           "fullscreen_window": "全屏窗口", "fullscreen_d3d": "全屏游戏", "audio_playing": "正在播放音频",
           "dnd": "免打扰", "input_busy": "输入忙碌", "fullscreen_wait_expired": "全屏或免打扰等待超时",
           "foreground_check_error": "前台检测失败",
           "display_required": "应用要求常亮", "presentation_mode": "演示模式", "gamepad_active": "手柄使用中",
           "sensor_unavailable": "空闲检测不可用", "gate_check_error": "空闲检测异常",
           "wx_media_unconfirmed": "媒体已提交，未确认，请勿重发", "wx_media_failed": "媒体提交失败",
           "database_error": "数据库异常", "database_warn": "请检查数据库", "windows_error": "小窗异常",
           "windows_warn": "请检查小窗", "mic_unbound": "虚拟麦未绑定", "mic_unavailable": "虚拟麦不可用",
           "process_missing": "微信未运行", "ws_disconnected": "业务连接已断开", "account_missing": "未绑定账号",
           "codec_missing": "缺少解码器", "probe_timeout": "检测超时", "probe_failed": "检测失败",
           "1400": "参数有误", "1403": "发送受限", "1404": "目标不存在", "1500": "投递失败", "1503": "服务繁忙",
           "voice_too_long": "语音过长", "voice_interrupted": "录音已被打断", "capsule_missing": "录音未启动",
           "voice_source_unavailable": "音频源不可用", "voice_database_unavailable": "消息库不可用",
           "voice_window_expiring": "语音发送时间不足", "voice_cancel_unconfirmed": "语音取消结果待确认",
           "voice_capture_lost": "录音中断", "voice_frame_unavailable": "录音画面不可用",
           "voice_playback_failed": "语音播放失败", "clipboard_busy": "剪贴板占用", "clipboard_changed": "剪贴板已更改",
           "window_missing": "小窗未打开", "window_changed": "小窗已变化", "editor_unavailable": "输入框不可用",
           "draft_or_unavailable": "有草稿或输入框不可用", "foreground_denied": "无法切入聊天窗",
           "focus_changed": "焦点已变化", "paste_denied": "粘贴失败", "enter_denied": "提交失败",
           "worker_busy": "发送队列忙碌", "idle_probe_timeout": "空闲检测超时", "idle_gate": "等待空闲"}
MODULES = {"bridge": "主控", "wx_reader": "收信", "wx_sender": "发信", "wx_desktop": "桌面门禁",
           "wx_media": "媒体", "wx_voice": "语音", "dashboard": "控制台", "runtime": "运行环境",
           "status_exporter": "状态监测"}


def log_summary(message):
    from status_exporter import alert_label
    fixed = {"WeChatBridge 已启动": "桥接启动", "已连接 AstrBot OneBot 端点": "OneBot 已连接",
             "图片缓存完成 variant=hd": "高清图片已缓存"}
    for prefix, label in (("wx_media_unconfirmed", REASONS["wx_media_unconfirmed"]),
                          ("微信文字等待重聚", "微信文字等待重聚"),
                          ("微信文字已放弃", "微信文字已放弃"),
                          ("微信文字等待后已发出", "微信文字等待后已发出"),
                          ("微信文字部分送达", "微信文字部分送达"),
                          ("微信发送失败", "微信发送失败"),
                          ("OneBot WebSocket 已断开", "业务连接已断开"),
                          ("发送者映射等待超时", "发送者映射等待超时，已跳过消息"),
                          ("微信轮询失败", "微信收信异常，下轮重试"),
                          ("连接结束，放弃", "已丢弃断线时的待发请求"),
                          ("微信投递失败", "消息投递失败，已跳过")):
        if message.startswith(prefix):
            return label
    return alert_label(message) or fixed.get(message, "桥接运行记录 · 详情已隐藏")


class LogBuffer(logging.Handler):
    def __init__(self, capacity=2048):
        super().__init__(logging.INFO)
        self.rows = deque(maxlen=capacity)
        self.seq = time.time_ns() // 1000

    def emit(self, record):
        module = MODULES.get(record.module, "系统")
        level = "ERROR" if record.levelno >= 40 else "WARN" if record.levelno >= 30 else "INFO"
        label = log_summary(record.msg if isinstance(record.msg, str) else "")
        self.seq += 1
        self.rows.append(dict(seq=self.seq, at=int(record.created), module=module, level=level,
                              message=label, msg=label))

    def page(self, after, level):
        with self.lock:
            seq, rows = self.seq, list(self.rows)
        gap = bool(after and (after > seq or after < (rows[0]["seq"] - 1 if rows else seq)))
        return {"items": [r for r in rows if (gap or r["seq"] > after) and (not level or r["level"] == level)],
                "gap": gap, "next": seq}


def logs(path, level):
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
                label = log_summary(msg)
                rows.append({"module": "主控", "at": stamp, "seq": previous, "level": severity, "message": label, "msg": label})
    return rows[-100:]


def shard_names(root, keys):
    names = {CONTACT, "message/message_0.db", "message/media_0.db"}
    pattern = r"message/(?:message|media)_\d+\.db|emoticon/emoticon\.db"
    names.update(k for k in keys if re.fullmatch(pattern, k))
    names.update("message/" + p.name for p in (root / "message").iterdir()
                 if re.fullmatch(pattern, "message/" + p.name))
    if (root / "emoticon/emoticon.db").is_file():
        names.add("emoticon/emoticon.db")
    return sorted(names)


def codec_ready():
    import wx_media
    executable = wx_media.ffmpeg_executable()
    if not executable:
        return False
    for option, codec in (("-decoders", b"hevc"), ("-encoders", b"png")):
        listing = subprocess.run([executable, "-hide_banner", option], capture_output=True,
            stdin=subprocess.DEVNULL, timeout=2, creationflags=subprocess.CREATE_NO_WINDOW)
        if listing.returncode or not any(len(line.split()) >= 2 and line.split()[1] == codec
                                         for line in listing.stdout.splitlines()):
            return False
    return True


def check(state, code, advice, **details):
    return dict(state=state, code=code, advice=advice, checked_at=int(time.time()), **details)


def aggregate(rows, code, advice):
    state = next((s for s in ("error", "unknown", "warn") if any(r["state"] == s for r in rows)), "ok")
    if not rows:
        state = "unknown"
    return check(state, code + "_" + state, "检查通过" if state == "ok" else advice)


async def selfcheck(bridge):
    from status_exporter import collect_targets
    from wx_sender import account_pids, status_windows
    from wx_voice import virtual_mic_status
    reader, cfg = bridge.reader, bridge.c
    root = reader.root
    targets, _ = collect_targets(cfg, reader, bridge.ids.db)
    titles = [title for _, _, title in targets]

    async def probe(fn, *args, timeout=2, **kw):
        try:
            key = args[0] if fn is probe_shard else "selfcheck"
            return await bridge._probe(timeout, fn, *args, probe_key=key, **kw)
        except (TimeoutError, subprocess.TimeoutExpired):
            return check("unknown", "probe_timeout", "检查超时，请稍后重试。")
        except Exception as exc:
            logging.warning("只读体检失败 (%s)", type(exc).__name__)
            return check("unknown", "probe_failed", "无法读取，请核对登录状态及文件权限。")

    async def database():
        keys = await probe(reader.refresh_keys)
        failure = keys if keys.get("state") == "unknown" else None
        if failure:
            keys = {}
        names = await probe(shard_names, root, keys)
        discovery = names if isinstance(names, dict) else None
        if discovery:
            names = sorted(set(SHARDS) | {k for k in keys if re.fullmatch(r"message/(?:message|media)_\d+\.db", k)})
        async def one(name):
            info = await probe(probe_shard, root / name, keys.get(name))
            if "state" in info:
                return info
            if not info["readable"]:
                return check("error", "db_unreadable", "分片不可读，请确认账号目录和文件权限。")
            if failure:
                return failure
            if not info["matched"]:
                return check("error", "key_invalid" if name in keys else "key_missing", "请检查此分片对应的本机密钥。")
            return check("ok", "db_readable", "分片可读，密钥匹配。")
        shards = dict(zip((Path(n).name for n in names), await asyncio.gather(*(one(n) for n in names))))
        if discovery:
            shards["discovery"] = discovery
        return shards

    async def desktop():
        account = await probe(account_pids, root)
        if isinstance(account, dict):
            return account, [dict(account, id=i) for i in range(1, len(titles)+1)], account
        holders, family = account
        process = (check("ok", "process_alive", "微信已登录。", pids=sorted(holders)) if holders else
                   check("error", "process_missing", "请启动微信并登录绑定账号。"))
        matches, mic = await asyncio.gather(
            probe(status_windows, root, {t for t in titles if t}, account=account),
            probe(virtual_mic_status, family, cfg, force_refresh=True))
        rows = []
        for i, title in enumerate(titles, 1):
            if isinstance(matches, dict):
                row = matches
            else:
                found = matches[1].get(title) if matches[0] and title else None
                if found == [True]:
                    row = check("ok", "window_open", "独立小窗可见。")
                elif found == [False]:
                    row = check("warn", "window_minimized", "请还原独立小窗。")
                else:
                    row = check("error", "window_missing", "双击微信会话弹出独立小窗，检查是否重名。")
            rows.append(dict(row, id=i))
        if not isinstance(mic, dict):
            ready, reason = mic
            mic = (check("ok", "mic_ready", "虚拟麦已就绪。") if ready and holders else
                   check("warn", "mic_unbound", "虚拟麦未绑定，请在系统声音设置中选择微信输入设备。")
                   if reason == "virtual_mic_unbound" else
                   check("error", "mic_unavailable", "请检查虚拟音频设备和微信登录状态。"))
        return process, rows, mic

    shards, (process, rows, mic), codec = await asyncio.gather(database(), desktop(), probe(codec_ready, timeout=5))
    connected = bridge.ws is not None and not bridge.ws.closed
    return {"weixin": process, "windows": rows, "shards": shards, "virtual_mic": mic,
            "window": aggregate(rows, "windows", "请到会话与窗口映射检查每个小窗。" if rows else "请先授权会话。"),
            "database": aggregate(list(shards.values()), "database", "请检查全部分片及对应密钥。"),
            "ws": check("ok", "ws_connected", "业务连接正常。") if connected else
                  check("error", "ws_disconnected", "请检查 OneBot 服务、地址及令牌。"),
            "ffmpeg": codec if isinstance(codec, dict) else check("ok", "codec_ready", "高清图解码可用。")
                      if codec else check("warn", "codec_missing", "请检查 FFmpeg 的 HEVC 和 PNG 支持。")}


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
