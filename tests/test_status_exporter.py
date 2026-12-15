import asyncio
from contextlib import closing
import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest


import status_exporter as exporter


def test_atomic_js(tmp_path, monkeypatch):
    target = tmp_path / "status.js"
    target.write_text("old", encoding="utf-8")
    replace = exporter.os.replace
    snapshot = {"updated_at": 123, "label": "体检</script>"}

    def inspect(source, dest):
        assert source.parent == target.parent and source.suffix == ".tmp"
        assert dest == target and dest.read_text(encoding="utf-8") == "old"
        replace(source, dest)

    monkeypatch.setattr(exporter.os, "replace", inspect)
    exporter.write_snapshot(target, snapshot)
    assert json.loads(target.read_text(encoding="utf-8").removeprefix(
        "window.WECHAT_BRIDGE_STATUS = ").removesuffix(";\n")) == snapshot
    assert list(tmp_path.iterdir()) == [target]


def test_failed_replace_keeps_old_snapshot(tmp_path, monkeypatch):
    target = tmp_path / "status.js"
    target.write_text("old", encoding="utf-8")

    def denied(*_):
        raise PermissionError("synthetic")

    monkeypatch.setattr(exporter.os, "replace", denied)
    with pytest.raises(PermissionError):
        exporter.write_snapshot(target, {"updated_at": 123})
    assert target.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [target]


def test_private_data_and_window_states():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE private_acl (short_id, wxid, status, nickname, remark)")
    db.executemany("INSERT INTO private_acl VALUES (?,?,?,?,?)", [
        (1, "wxid_example_8", "approved", "小示例", ""),
        (2, "wxid_example_9", "pending", "wxid_example_9", ""),
        (3, "wxid_example_10", "ignored", "example_account", ""),
    ])
    config = {"owner_wxids": {"wxid_example_11": 1}, "allowed_groups": ["10000012@chatroom"]}
    reader = SimpleNamespace(unique_title={
        "wxid_example_11": "Fake Owner Title",
        "10000012@chatroom": "Fake Group Title",
    }.get)
    targets, acl = exporter.collect_targets(config, reader, db)
    windows = exporter.describe_windows(targets, {
        "Fake Owner Title": [True], "Fake Group Title": [False],
    }, 120)
    assert [row["state"] for row in windows] == ["minimized", "open", "missing"]
    assert acl == {"approved_count": 1, "ignored_count": 1, "pending_count": 1,
                   "pending_items": [{"short_id": 2, "masked_name": "已隐藏"}]}
    serialized = json.dumps([windows, acl], ensure_ascii=False)
    assert all(value not in serialized for value in (
        "wxid_example_12", "example_account", "Fake Owner Title", "Fake Group Title", "小示例"))


def test_alerts_do_not_format_untrusted_messages():
    alerts = exporter.RecentAlerts()
    for level, message in [(logging.WARNING, "微信发送失败 (%s)")] * 6 + [(logging.ERROR, "%s")]:
        alerts.handle(logging.LogRecord("root", level, "", 0, message,
                                        ("wxid_example_13 chat body",), None))
    assert len(alerts.items) == 5
    assert alerts.items[-1]["level"] == "ERROR"
    data = json.dumps(list(alerts.items), ensure_ascii=False)
    assert "wxid_***" in data
    assert "wxid_example_13" not in data and "chat body" not in data


@pytest.mark.parametrize(("template", "label"), [
    ("微信图片已延迟 (%s)", "电脑忙碌，图片已延后发送"),
    ("微信安全门禁跳过随附媒体 reason=%s", "闲时门禁未满，已跳过随附媒体"),
    ("微信发送避让 (%s)", "检测到键鼠操作，文本发送已避让"),
    ("微信语音已避让 (%s)", "语音已避让，自动改发文字"),
    ("%s 快照暂不可用，下轮再读", "微信数据库暂不可读"),
])
def test_alert_and_log_tail_share_redaction(tmp_path, template, label):
    from dashboard_data import logs

    alerts = exporter.RecentAlerts()
    record = logging.LogRecord("root", logging.INFO, "", 0, template, ("private fixture",), None)
    alerts.handle(record)
    path = tmp_path / "bridge.log"
    path.write_text(logging.Formatter("%(asctime)s %(levelname)s %(message)s").format(record), encoding="utf-8")
    assert [row["message"] for row in alerts.snapshot()] == [label]
    assert [row["message"] for row in logs(path, "")] == [label]


@pytest.mark.parametrize("failure", ["collector", "disk", "locked_acl"])
def test_snapshot_failure_does_not_end_task_group(tmp_path, monkeypatch, failure):
    path = tmp_path / "status.js"
    db = sqlite3.connect(tmp_path / "acl.sqlite3")
    db.execute("CREATE TABLE private_acl (short_id, wxid, status, nickname, remark)")
    if failure == "locked_acl":
        db.execute("BEGIN EXCLUSIVE")
    config = {"status_export_path": str(path), "owner_wxids": {}, "allowed_groups": []}
    bridge = SimpleNamespace(c=config, ws=None, ids=SimpleNamespace(db=db), reader=None)
    attempted = asyncio.Event()
    original = exporter.write_snapshot
    publish = exporter.StatusExporter.publish

    def probe(titles, threshold):
        if failure == "collector":
            raise RuntimeError("synthetic")
        return {"wechat_alive": False}, {}

    def write(target, snapshot):
        assert snapshot["wechat_alive"] is False
        if failure == "disk":
            raise OSError("synthetic")
        original(target, snapshot)

    async def verify():
        status = exporter.StatusExporter()
        loop = asyncio.get_running_loop()
        errors = []

        def observe(*args):
            try:
                return publish(*args)
            except Exception as exc:
                errors.append(type(exc))
                raise
            finally:
                loop.call_soon_threadsafe(attempted.set)

        monkeypatch.setattr(status, "publish", observe)
        monkeypatch.setattr(exporter, "write_snapshot", write)
        async with asyncio.TaskGroup() as group:
            health = group.create_task(status.run(bridge, probe))
            await asyncio.wait_for(attempted.wait(), 2.5)
            assert not health.done()
            health.cancel()
        assert not path.exists()
        assert errors == [{"collector": RuntimeError, "disk": OSError,
                           "locked_acl": sqlite3.OperationalError}[failure]]

    try:
        asyncio.run(verify())
    finally:
        db.close()


def test_send_alerts_keep_only_the_designated_safe_reason():
    alerts = exporter.RecentAlerts()
    for template in ("微信发送失败 (%s)", "微信连续发送失败 (%d次): %s"):
        record = logging.LogRecord("root", logging.ERROR, "", 0, template,
                                   ("wxid_example_13",), None)
        record.wechat_send_failure_reason = "会话窗不可用"
        alerts.handle(record)
    messages = [entry["message"] for entry in alerts.snapshot()]
    assert messages == ["微信发送失败：会话窗不可用", "微信连续发送失败：会话窗不可用"]


def test_db_write_status_uses_only_message_shards_and_nonempty_wal(tmp_path):
    from datetime import datetime

    now = int(datetime(2026, 11, 27, 12).timestamp())
    directory = tmp_path / "message"
    directory.mkdir()
    files = {"message_0.db": (now - 7200, bytes(64)),
             "message_0.db-wal": (now - 4000, bytes(64)),
             "message_1.db": (now - 8000, bytes(64)),
             "message_1.db-wal": (now, b""),
             "message_resource.db": (now, bytes(64))}
    for name, (stamp, content) in files.items():
        path = directory / name
        path.write_bytes(content)
        exporter.os.utime(path, (stamp, stamp))
    reader = SimpleNamespace(root=tmp_path,
                             shards=lambda: ["message/message_0.db", "message/message_1.db"])
    snapshot = exporter.db_write_status(reader, now)
    assert snapshot["db_last_write_at"] == now - 4000
    assert snapshot["db_quiet_sec"] == 4000
    assert snapshot["db_quiet_hint"]


def test_db_write_status_when_no_message_shards(tmp_path):
    reader = SimpleNamespace(root=tmp_path, shards=lambda: [])
    assert exporter.db_write_status(reader, 123) == {"db_last_write_at": None, "db_quiet_sec": None}


def test_onebot_text_send_failure_has_safe_reason():
    from time import monotonic
    from .bridge_fixtures import peer_key, send_request
    from .test_wechat_bridge import DeliveryV11Tests, GROUP

    async def verify():
        bridge = DeliveryV11Tests().bridge_for(sent=False)
        bridge.inbound[peer_key(bridge, GROUP)] = monotonic()
        bridge.sender.last_error = "sensitive fixture error"
        request = send_request(bridge, GROUP, "synthetic text", echo="synthetic_echo")
        response = await bridge.send_action(request)
        assert response["status"] == "failed"
        assert response["retcode"] == 1500
        assert response["echo"] == "synthetic_echo"
        assert "sensitive fixture" not in str(response)
        assert not bridge.sends
        bridge.ids.db.close()

    asyncio.run(verify())


def test_stable_status_coalesces_disk_writes_but_keeps_heartbeat(tmp_path, monkeypatch):
    from unittest.mock import Mock

    acl = tmp_path / "acl.db"
    with closing(sqlite3.connect(acl)) as db:
        db.execute("CREATE TABLE private_acl(short_id,wxid,status,nickname,remark)")
    write = Mock()
    monkeypatch.setattr(exporter, "write_snapshot", write)
    cfg = {"owner_wxids": {}, "allowed_groups": []}
    alerts = exporter.RecentAlerts()
    last = None
    for stamp, online in ((10, True), (13, True), (25, True), (27, False)):
        snapshot = {"updated_at": stamp, "media_idle_sec": 30, "ws_connected": online}
        last = exporter.StatusExporter.publish(
            tmp_path / "status.js", acl, cfg, None, snapshot,
            lambda *_: ({"idle_sec": stamp + 5}, {}), alerts, last)
        assert "windows" in snapshot
    assert [call.args[1]["updated_at"] for call in write.call_args_list] == [10, 25, 27]
