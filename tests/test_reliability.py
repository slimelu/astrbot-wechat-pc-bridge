"""Bounded retries, honest delivery receipts and local console boundaries."""
import asyncio
from contextlib import closing
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from unittest.mock import AsyncMock, Mock

from aiohttp.test_utils import TestClient, TestServer
import pytest
import win32security

import dashboard_data
from dashboard import dashboard_app
from dashboard_auth import load_token
import runtime
import wx_desktop
import wx_reader
import wx_sender
from .bridge_fixtures import peer_key, send_request
from .test_console import HEADERS, PAGE, model
from .test_reader_new_tables import setup, reader, add, FIRST, SHARD, poll
from . import test_wechat_bridge as fixtures


@pytest.mark.parametrize("late", [True, False])
def test_sender_mapping_holds_cursor_until_resolved_or_timeout(setup, late, caplog, monkeypatch):
    root, path = setup
    r = reader(root)
    add(path, FIRST, "old")
    assert not poll(r)
    add(path, FIRST, "waiting", "after")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE {wx_reader.message_table(FIRST)} SET real_sender_id=99 WHERE local_id=2")
    assert not poll(r) and r.points[SHARD, FIRST][0] == 1
    assert not poll(r)
    if late:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO Name2Id(rowid,user_name) VALUES(99,?)", (FIRST,))
        assert poll(r) == ["waiting", "after"]
        assert r.sender_timeouts == 0
    else:
        tick, _ = r.sender_wait[SHARD, FIRST, 2, 1]
        r.sender_wait[SHARD, FIRST, 2, 1] = (tick-11, False)
        assert poll(r, commit=False) == ["after"]
        assert poll(r) == ["after"]
        assert r.sender_timeouts == 1 and "累计 1 条" in caplog.text
    assert not poll(r) and not r.sender_wait and r.points[SHARD, FIRST][0] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "gif"])
async def test_media_confirm_timeout_reports_error_without_replaying(monkeypatch, kind):
    from types import SimpleNamespace
    bridge = fixtures.DeliveryV11Tests().bridge_for({"dashboard": {"enabled": True}})
    bridge.inbound[peer_key(bridge, fixtures.GROUP)] = time.monotonic()
    now = [0.]
    monkeypatch.setattr(wx_sender, "time", SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda delta: now.__setitem__(0, now[0]+delta)))
    monkeypatch.setattr(wx_desktop, "_sent_state", Mock(side_effect=sqlite3.OperationalError("private")))
    monkeypatch.setattr(wx_desktop, "check_send_idle", lambda *a: (True, "idle"))
    detail = {}
    assert not wx_sender.confirm_sent((bridge.reader, fixtures.GROUP), kind, {}, report=detail)
    assert detail == {"elapsed_ms": 5000, "last_error": "OperationalError"}
    req = send_request(bridge, fixtures.GROUP, [{"type": "image", "data": {"file": "base64://AAAA"}}])
    bridge.deliver_images = AsyncMock(side_effect=wx_sender.MediaUnconfirmed(**detail))
    result = await bridge.send_action(req)
    assert result["retcode"] == 1500 and result["data"]["wx_media_unconfirmed"] is True
    assert "wx_media_deferred" not in result["data"] and result["data"]["confirm_ms"] == 5000
    event = bridge.dashboard.events[-1]
    assert event["code"] == "wx_media_unconfirmed" and event["last_error"] == "OperationalError"
    bridge.deliver_images.assert_awaited_once()
    bridge.deliver_images.side_effect = TimeoutError
    result = await bridge.send_action(req)
    assert result["data"]["wx_media_failed"] and not result["data"].get("wx_media_unconfirmed")
    assert bridge.dashboard.events[-1]["code"] == "wx_media_failed"


@pytest.mark.asyncio
async def test_business_heartbeat_and_status_fail_closed():
    bridge = fixtures.DeliveryV11Tests().bridge_for()
    assert not bridge.query("get_status", {}, None)["online"]
    bridge.health.snapshot = {"wechat_alive": True}
    bridge.health.snapshot_at = bridge.last_poll = time.monotonic()
    bridge.reader.last_decrypt_at = time.time()
    bridge.reader.missing_key_count = 0
    bridge.reader.receive_interrupted = False
    assert not bridge.business_status()["good"]
    bridge.reader.db_readable = True
    assert bridge.business_status()["good"] and bridge.business_status()["db_ok"]
    bridge.reader.receive_interrupted = True
    assert not bridge.query("get_status", {}, None)["good"]
    bridge.reader.receive_interrupted = False
    bridge.reader.missing_key_count = 1
    queue = asyncio.Queue()
    task = asyncio.create_task(bridge.heartbeat(Mock(send_json=queue.put), .01))
    try:
        event = await asyncio.wait_for(queue.get(), 1)
        assert event["meta_event_type"] == "heartbeat" and event["interval"] == 10
        assert event["status"]["online"] and not event["status"]["good"]
        assert event["status"]["missing_key_count"] == 1 and not event["status"]["db_ok"]
        bridge.health.snapshot_at -= 30
        assert not bridge.business_status()["online"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_revision_conflicts_dynamic_acl_and_search(model):
    b, path = model
    b.reader.names.update({f"example-{i}": f"contact {i}" for i in range(320)})
    b.reader.names["zz-last"] = "final fixture"
    for peer, status in (("example-1", "ignored"), ("example-2", "approved")):
        b.ids.db.execute("INSERT INTO private_acl(wxid,status,nickname,remark,updated_at) VALUES(?,?,'','',0)",
                         (peer, status))
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        h = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
        async def get(url):
            return await (await client.get("/api/"+url, headers=h)).json()
        async def post(url, **body):
            return await client.post("/api/"+url, headers=h, json=body)
        assert (await get("contacts?q=final"))["items"][0]["id"] == "zz-last"
        revision = (await get("settings"))["revision"]
        replies = await asyncio.gather(*(post("settings", revision=revision, changes={"media_idle_sec": n})
                                         for n in (30, 45)))
        assert sorted(r.status for r in replies) == [200, 409]
        for response in replies:
            assert {"errors", "applied", "restart_required"} <= (await response.json()).keys()
        before = path.read_bytes()
        assert json.loads(before)["private_extension"] == {"preserve": [1, 2]}
        wl = await get("whitelist")
        assert wl["items"][0]["source"] == "dynamic"
        assert (await post("whitelist/remove", id="example-2", revision=wl["revision"])).status == 409
        assert (await post("whitelist/add", id="example-1", type="private", revision=wl["revision"])).status == 409
        assert (await post("whitelist/add", id="zz-last", type="private")).status == 409
        assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_diagnostics_and_log_gap_are_safe(model):
    b, _ = model
    secret = "private-fixture"
    b.dashboard.record("out", "image", time.monotonic(), 1500, code=secret, last_error=secret)
    b.dashboard.record("out", "image", time.monotonic(), 1500, code="wx_media_unconfirmed", confirm_ms=50)
    b.c.update(bot_nickname=secret)
    b.last_reason = secret
    b.health.snapshot_at = time.monotonic()
    b.health.snapshot.update(windows=[{"state": "open", "label": secret}], media_gate_reason=secret)
    b.dashboard.logs = dashboard_data.LogBuffer(2)
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        h = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
        assert (await client.get("/api/diagnostics", headers=HEADERS)).status == 401
        first = (await (await client.get("/api/logs", headers=h)).json())["next"]
        for value in (secret, fixtures.GROUP, fixtures.USER, "cookie=" + secret):
            logging.warning("昵称 %s / " + secret, value)
        page = await (await client.get("/api/logs?after="+str(first), headers=h)).json()
        assert page["gap"] and len(page["items"]) == 2 and page["next"] > first
        assert all(r["module"] for r in page["items"])
        response = await client.get("/api/diagnostics", headers=h)
        summary = await response.text()
        assert response.content_type == "text/plain" and "窗口" in summary and "缓存" in summary
        for item in (secret, fixtures.GROUP, fixtures.USER, str(Path.home()), h["X-WeChatBridge-Token"]):
            assert item not in str(page) + summary
        status = await (await client.get("/api/status", headers=h)).json()
        assert secret not in json.dumps(status) and "nickname" not in status["account"]
        assert "媒体已提交，未确认，请勿重发" in summary
        assert "True" not in summary and "False" not in summary and "None" not in summary
        assert status["windows"] == [{"state": "open", "id": 1}]
        assert {"queue_depth", "backoff_sec", "uptime_sec", "memory_bytes", "stale", "age_sec"} <= status.keys()
        assert {"hits", "misses", "bytes", "evictions"} == status["cache"].keys()


def test_config_acl_and_medium_label_preserved(model):
    from dashboard_config import save, revision
    b, path = model
    subprocess.run(["icacls", str(path), "/setintegritylevel", "M"], timeout=5, check=True,
                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    def descriptor():
        mask = win32security.DACL_SECURITY_INFORMATION | win32security.LABEL_SECURITY_INFORMATION
        sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, mask)
        return win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, mask)
    before = descriptor()
    assert "ML;" in before
    save(b, path, dict(action="settings", revision=revision(path.read_bytes()), fields={"media_idle_sec": 11}))
    assert descriptor() == before


def test_standalone_console_and_stop_contract():
    page = PAGE.read_text(encoding="utf8")
    for name in ("style", "script"):
        assert page.count("<"+name+">") == page.count("</"+name+">") == 1
    assert not re.search(r"\s(?:style|on\w+)\s*=|(?:src|href)=['\"](?!#)|@import|https?://", page, re.I)
    assert "get('demo')==='1'" in page and "const demo=" in page and "offline()" in page
    script = PAGE.with_name("Stop-WeChatBridge.cmd").read_text()
    assert "taskkill" not in script.lower()
    assert script.index("OpenExisting") < script.index("WaitForExit") < script.index("Stop-Process -InputObject")
    assert "GetFullPath" in script and "CommandLine -match" in script


@pytest.mark.parametrize("disappears", [True, False])
def test_same_local_id_sender_wait_uses_full_cursor(setup, monkeypatch, disappears):
    from contextlib import nullcontext
    root, path = setup
    r = reader(root)
    table = wx_reader.message_table(FIRST)
    with closing(sqlite3.connect(":memory:")) as db:
        monkeypatch.setattr(wx_reader, "snapshot", lambda *args: nullcontext(db))
        monkeypatch.setattr(wx_reader, "fingerprint", lambda p: (db.total_changes, 0, 1, 1) if p == path else None)
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.execute("INSERT INTO Name2Id VALUES(?)", (FIRST,))
        db.execute(f"CREATE TABLE {table}(local_id,sort_seq,server_id,local_type,create_time,real_sender_id,message_content,compress_content,source)")
        def insert(seq, user):
            db.execute(f"INSERT INTO {table} VALUES(5,?,?,1,?,?,?,NULL,NULL)",
                       (seq, seq, int(time.time()), user, str(seq)))
        insert(1, 1)
        assert not poll(r)
        insert(2, 99)
        assert not poll(r)
        key = SHARD, FIRST, 5, 2
        tick, warned = r.sender_wait[key]
        assert not poll(r) and r.sender_wait[key] == (tick, False)
        if disappears:
            db.execute(f"DELETE FROM {table} WHERE sort_seq=2")
            assert not poll(r) and not r.sender_wait
        else:
            r.sender_wait[key] = (tick - 11, False)
        insert(3, 1)
        assert poll(r) == ["3"] and r.points[SHARD, FIRST] == (5, 3)
        assert not r.sender_wait and r.sender_timeouts == int(not disappears)
        r.sender_wait.update({("gone", FIRST, i, 1): (tick-301, False) for i in range(4096)})
        insert(4, 99)
        assert not poll(r) and not r.sender_wait and r.points[SHARD, FIRST] == (5, 3)
        assert not poll(r) and (SHARD, FIRST, 5, 4) in r.sender_wait


@pytest.mark.asyncio
async def test_unconfirmed_middle_segment_is_never_success(monkeypatch):
    bridge = fixtures.DeliveryV11Tests().bridge_for({"dashboard": {"enabled": True}}, sent=True)
    bridge.inbound[peer_key(bridge, fixtures.GROUP)] = time.monotonic()
    monkeypatch.setattr(wx_desktop, "check_send_idle", lambda *a: (True, "idle"))
    bridge.deliver_images = AsyncMock(side_effect=wx_sender.MediaUnconfirmed(123, "shards_changed"))
    request = send_request(bridge, fixtures.GROUP, [
        {"type": "text", "data": {"text": "before"}},
        {"type": "image", "data": {"file": "base64://AAAA"}},
        {"type": "text", "data": {"text": "after"}}])
    reply = await bridge.send_action(request)
    assert reply["retcode"] == 1500 and reply["message"] == "wx_media_unconfirmed"
    assert reply["data"]["segments"] == {"sent": [0], "unconfirmed": [1], "unsent": [2]}
    assert reply["data"]["wx_partial_delivery"] and reply["data"]["wx_media_unconfirmed"]
    assert dict(code=reply["message"], confirm_ms=123, last_error="shards_changed", result=1500).items() <= bridge.dashboard.events[-1].items()
    bridge.sender.send.assert_awaited_once()
    bridge.deliver_images.assert_awaited_once()


def test_config_interprocess_conflict_and_external_replace(model, monkeypatch):
    import sys
    import dashboard_config as io
    b, path = model
    raw = path.read_bytes()
    body = dict(action="settings", fields={"media_idle_sec": 9}, revision=io.revision(raw))
    with io.config_lock(path):
        code = ("import dashboard_config as io,sys;from pathlib import Path\n"
                "try:\n with io.config_lock(Path(sys.argv[1])): sys.exit(1)\n"
                "except io.Conflict: sys.exit(0)")
        subprocess.run([sys.executable, "-B", "-c", code, str(path)], timeout=8, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        with pytest.raises(PermissionError):
            path.write_bytes(b"invalid")
    assert path.read_bytes() == raw
    external = json.dumps(dict(json.loads(raw), new_extension=42)).encode()
    original = io.private_write
    def replace(target, data, **kw):
        if target == path:
            temp = path.with_suffix(".other")
            temp.write_bytes(external)
            with pytest.raises(PermissionError):
                temp.replace(path)
            # A writer using ReplaceFile instead of a normal rename can
            # still swap the target. Check the revision again at commit.
            original(path, external)
        original(target, data, **kw)
    monkeypatch.setattr(io, "private_write", replace)
    with pytest.raises(io.Conflict):
        io.save(b, path, body)
    assert path.read_bytes() == external
    monkeypatch.setattr(io, "private_write", original)
    io.save(b, path, dict(body, revision=io.revision(external)))
    assert json.loads(path.read_bytes())["new_extension"] == 42


@pytest.mark.asyncio
async def test_pending_account_and_public_endpoint_contract(model, monkeypatch):
    b, path = model
    candidate = dict(id="second", label="fixture", account="second", folder="folder", parent=str(path.parent), nickname="",
                     data_dir="fixture", db_ok=True, key_ok=True, last_seen=None)
    monkeypatch.setattr(dashboard_data, "accounts", lambda *a, **kw: {"items": [dict(candidate)]})
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        h = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
        async def get(route):
            response = await client.get("/api/"+route, headers=h)
            assert response.status == 200
            return await response.json()
        settings = await get("settings")
        assert settings["private_url"] is False
        raw = path.read_bytes()
        resp = await client.post("/api/settings", headers=h,
                                 json={"changes": {"ws_url": ""}, "revision": settings["revision"]})
        assert resp.status == 400 and path.read_bytes() == raw
        resp = await client.post("/api/accounts/bind", headers=h,
                                 json={"id": "second", "revision": settings["revision"]})
        assert resp.status == 200
        row = (await get("accounts"))["items"][0]
        assert row["pending"] and not row["active"]
        assert (await get("settings"))["revision"] != settings["revision"]
        empty = {"available": False, "items": [], "total": 0}
        assert await get("contacts") == empty
        b.reader = None
        path.write_bytes(raw)
        assert await get("contacts") == empty
        path.write_text(json.dumps(dict(json.loads(raw), ws_url="ws://localhost/?secret=fixture")))
        assert (await get("settings"))["private_url"] is True
