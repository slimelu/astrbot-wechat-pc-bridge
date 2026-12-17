import asyncio
from collections import deque
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from runtime import DATA
from wx_files import atomic_write
import time


ROOT = Path(__file__).resolve().parent
PREFIX = "window.WECHAT_BRIDGE_STATUS = "
ALERTS = (
    ("微信语音发送结果待确认", "语音发送结果待确认（未补发防双发）"),
    ("微信图片已延迟", "电脑忙碌，图片已延后发送"),
    ("微信安全门禁跳过随附媒体", "闲时门禁未满，已跳过随附媒体"),
    ("微信发送避让", "检测到键鼠操作，文本发送已避让"),
    ("微信语音已避让", "语音已避让，自动改发文字"),
    ("OneBot WebSocket 已断开", "OneBot WebSocket 已断开"),
    ("OneBot 上报中断", "OneBot 上报中断"),
    ("微信发送失败", "微信发送失败（会话 wxid_***）"),
    ("微信连续发送失败", "微信连续发送失败"),
    ("微信独立窗恢复失败", "微信独立窗恢复失败"),
    ("微信独立窗无法恢复", "请手动打开独立会话窗"),
    ("微信独立窗缺失，空闲门禁已跳过", "电脑使用中，已跳过窗口恢复"),
    ("数据库密钥暂不可用", "数据库密钥暂不可用"),
    ("真人输入监测已停止", "键鼠空闲传感器已停止"),
)


def alert_label(message):
    label = next((label for prefix, label in ALERTS if message.startswith(prefix)), None)
    return label or ("微信数据库暂不可读" if "快照暂不可用" in message else None)


class RecentAlerts(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.items = deque(maxlen=5)

    def emit(self, record):
        # Log arguments and tracebacks can contain chat data. Only the sender sets the safe reason.
        template = record.msg if isinstance(record.msg, str) else ""
        description = alert_label(template)
        for prefix in ("微信发送失败", "微信连续发送失败"):
            if template.startswith(prefix) and (reason := getattr(record, "wechat_send_failure_reason", None)):
                description = f"{prefix}：{reason}"
                break
        if description is None and record.levelno < logging.WARNING:
            return
        level = ("ERROR" if record.levelno >= logging.ERROR else
                 "WARNING" if record.levelno >= logging.WARNING else "INFO")
        self.items.append({"at": int(record.created), "level": level,
                           "message": description or "桥接运行告警，详见本机日志"})

    def snapshot(self):
        with self.lock:
            return list(self.items)


def masked_name(name, peer):
    name = name.strip()
    if (name and name.casefold() != peer.casefold() and "wxid_" not in name.casefold()
            and re.match(r"[\u4e00-\u9fff]", name)):
        return name[0] + "***"
    return "已隐藏"


def collect_targets(config, reader, db):
    owners = config["owner_wxids"]
    static = dict.fromkeys(config.get("allowed_private_wxids", ()))
    targets, pending = [], []
    approved_count = ignored_count = 0

    def add(peer, kind, label):
        title = reader.unique_title(peer)
        targets.append((label, kind, title if title != peer else None))

    for index, group in enumerate(config["allowed_groups"], 1):
        add(group, "group", f"允许群聊 #{index}")
    for index, owner in enumerate(owners, 1):
        add(owner, "owner", "号主私聊" if len(owners) == 1 else f"号主私聊 #{index}")
    rows = db.execute("""SELECT short_id, wxid, status, nickname, remark
                         FROM private_acl ORDER BY short_id""")
    for short_id, peer, status, nick, remark in rows:
        is_static = peer in static
        static.pop(peer, None)
        if peer in owners:
            continue
        if status == "ignored":
            ignored_count += 1
        elif status == "approved" or is_static:
            approved_count += 1
            add(peer, "private", f"好友 #{short_id}（{masked_name(remark or nick, peer)}）")
        else:
            pending.append({"short_id": short_id, "masked_name": masked_name(remark or nick, peer)})
    for peer in static:
        if peer not in owners:
            approved_count += 1
            add(peer, "private", f"白名单好友 #{approved_count}")
    acl = {"approved_count": approved_count, "pending_count": len(pending),
           "ignored_count": ignored_count, "pending_items": pending}
    return targets, acl


def describe_windows(targets, matches, threshold):
    windows = []
    for label, kind, title in targets:
        candidates = matches.get(title, ())
        state, detail = "missing", "请双击对应会话手动弹出独立窗"
        if not title:
            detail = "会话窗标题未知或重名"
        elif len(candidates) > 1:
            detail = "有多个同名窗口，无法确认"
        elif candidates == [True]:
            state, detail = "open", "独立窗可见"
        elif candidates == [False]:
            state, detail = "minimized", f"最小化或隐藏，空闲满 {threshold:g} 秒后可尝试恢复"
        windows.append({"label": label, "kind": kind, "state": state, "detail": detail})
    return windows


def db_write_status(reader, now):
    latest = None
    if reader is not None:
        try:
            for shard in reader.shards():
                main = reader.root / shard
                for path in (main, main.with_suffix(".db-wal")):
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    if path == main or stat.st_size > 32:
                        latest = max(latest or 0, int(stat.st_mtime))
        except OSError:
            pass
    quiet = max(0, now - latest) if latest is not None else None
    status = {"db_last_write_at": latest, "db_quiet_sec": quiet}
    if quiet is not None and quiet > 3600 and 8 <= time.localtime(now).tm_hour < 22:
        status["db_quiet_hint"] = "微信消息库超过一小时未写入"
    return status


def write_snapshot(path, snapshot):
    payload = PREFIX + json.dumps(snapshot, allow_nan=False) + ";\n"
    atomic_write(path, payload.encode("utf-8"))


def _status_js_path(config):
    configured = config.get("status_js_path") or config.get("status_export_path")
    if configured:
        return ROOT / configured
    return DATA / "wechat-status.js"


class StatusExporter:
    def __init__(self):
        self.started = int(time.time())
        self.changed = asyncio.Event()
        self.snapshot = {}
        self.snapshot_at = None

    async def run(self, bridge, probe):
        path = _status_js_path(bridge.c)
        dashboard = getattr(bridge, "dashboard", None)
        alerts = RecentAlerts()
        logger = logging.getLogger()
        logger.addHandler(alerts)
        acl_path = previous = None
        warn_after = 0.0
        try:
            while True:
                self.changed.clear()
                started = time.monotonic()
                snapshot = {}
                try:
                    if acl_path is None:
                        # The existing connection supplies its in-memory database filename only.
                        acl_path = bridge.ids.db.execute("PRAGMA database_list").fetchone()[2]
                    threshold = float(bridge.c.get("media_idle_sec", 120))
                    ws = bridge.ws
                    snapshot = {"version": 1, "pid": os.getpid(), "started_at": self.started,
                                "updated_at": int(time.time()),
                                "ws_connected": ws is not None and not ws.closed,
                                "media_idle_sec": threshold,
                                "consecutive_send_failures": getattr(
                                    getattr(bridge, "sender", None), "consecutive_send_failures", 0)}
                    if dashboard is not None:
                        snapshot["pause_remaining_sec"] = dashboard.pause_remaining()
                        snapshot.update(ws_attempts=bridge.ws_attempts, ws_reconnects=bridge.ws_reconnects,
                                        last_decrypt_at=getattr(bridge.reader, "last_decrypt_at", None))
                    previous = await asyncio.to_thread(self.publish, path, acl_path, bridge.c, bridge.reader,
                                                       snapshot, probe, alerts, previous)
                except Exception as exc:
                    if time.monotonic() >= warn_after:
                        logging.warning("微信状态导出失败 (%s)", type(exc).__name__)
                        warn_after = time.monotonic() + 60
                finally:
                    if "windows" in snapshot:
                        self.snapshot = snapshot
                        self.snapshot_at = time.monotonic()
                try:
                    delay = 15 - (time.monotonic() - started)
                    if previous and previous is not snapshot and "windows" in snapshot:
                        delay = min(delay, previous["updated_at"] + 15 - time.time())
                    await asyncio.wait_for(self.changed.wait(), timeout=max(0, delay))
                except TimeoutError:
                    pass
                await asyncio.sleep(max(0, 2 - (time.monotonic() - started)))
        finally:
            logger.removeHandler(alerts)
            alerts.close()

    @staticmethod
    def publish(path, acl_path, config, reader, snapshot, probe, alerts, previous=None):
        uri = Path(acl_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
            targets, acl = collect_targets(config, reader, db)
        health, matches = probe({title for _, _, title in targets if title}, snapshot["media_idle_sec"])
        snapshot.update(health)
        snapshot.update(missing_key_count=getattr(reader, "missing_key_count", 0),
                        receive_interrupted=getattr(reader, "receive_interrupted", False))
        if snapshot.get("pause_remaining_sec", 0) > 0:
            snapshot.update(can_send_media=False, can_send_voice=False,
                            media_gate_reason="manual_pause", wx_voice_gate_reason="manual_pause")
        snapshot.update(db_write_status(reader, snapshot["updated_at"]), private_acl=acl,
                        windows=describe_windows(targets, matches, snapshot["media_idle_sec"]),
                        recent_alerts=alerts.snapshot())
        # Dashboard polls still refresh the in-memory view between disk heartbeats.
        if previous and 0 <= snapshot["updated_at"] - previous["updated_at"] < 15:
            changing = {"updated_at", "idle_sec", "db_quiet_sec"}
            if (snapshot.keys() == previous.keys()
                    and all(snapshot[k] == previous[k] for k in snapshot.keys() - changing)):
                return previous
        if path is not None:
            write_snapshot(path, snapshot)
        return snapshot
