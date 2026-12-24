import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import Mock

from aiohttp.test_utils import TestClient, TestServer
import pytest
import win32security
import runtime
from dashboard import DashboardState, dashboard_app
from dashboard_auth import load_token
import dashboard_config as config_io
import dashboard_data
from id_map import IdMap

HOST = "127.0.0.1:24561"
HEADERS = {"Host": HOST, "Origin": "http://" + HOST, "X-WeChatBridge-Action": "1"}
PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"
UNTRUSTED = '<img src=x data-console-fixture onerror="">'


@pytest.fixture
def model(tmp_path, monkeypatch):
    src = Path(runtime.__file__).parent / "config.example.json"
    (tmp_path / src.name).write_bytes(src.read_bytes())
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    cfg = json.loads(src.read_bytes())
    cfg.update(private_extension={"preserve": [1, 2]}, allowed_groups=[], owner_wxids={})
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    db = IdMap(":memory:", cfg)
    reader = SimpleNamespace(names={"example-peer": UNTRUSTED}, remarks={}, nicknames={})
    bridge = SimpleNamespace(c=cfg, ids=db, sender=SimpleNamespace(), reader=reader,
                             dashboard=DashboardState(), health=SimpleNamespace(changed=Mock(), snapshot={}, snapshot_at=None),
                             inbound={}, private_generation={})
    yield bridge, path
    db.db.close()


@pytest.mark.filterwarnings("error:It is recommended to use web.RequestKey")
def test_session_cookie_origin_header_and_csp(model):
    bridge, _ = model
    async def check():
        app = dashboard_app(bridge, 24561)
        token = load_token(runtime.DATA / "dashboard_token")
        async with TestClient(TestServer(app)) as client:
            async def get(path, **extra):
                return await client.get(path, headers={**HEADERS, **extra})
            assert await (await get("/api/health")).json() == {"ok": True}
            for endpoint in ("config", "status", "accounts", "windows", "logs", "contacts"):
                assert (await get("/api/" + endpoint)).status == 401
            assert (await client.post("/api/login", headers=HEADERS, json={"token": "bad"})).status == 401
            r = await client.post("/api/login", headers=HEADERS, json={"token": token})
            assert r.status == 200
            session = next(iter(r.cookies.values()))
            assert session["httponly"] and session["samesite"] == "Strict"
            cookie = {"Cookie": session.key + "=" + session.value}
            assert (await get("/api/config", **cookie)).status == 401
            cookie["X-Console-Session"] = (await r.json())["proof"]
            assert (await get("/api/config", **cookie)).status == 200
            assert (await get("/api/config", **cookie, Origin="http://else.invalid")).status == 403
            assert (await get("/api/config", **cookie, Host="else.invalid")).status == 403
            headers = {**HEADERS, **cookie}
            headers.pop("X-WeChatBridge-Action")
            assert (await client.post("/api/pause", headers=headers, json={})).status == 403
            guarded = {"X-WeChatBridge-Token": token}
            response = await get("/api/contacts?q=example", **guarded)
            assert (await response.json())["items"][0]["name"] == UNTRUSTED
            assert response.content_type == "application/json"
            index = await get("/")
            html = await index.text()
            for tag in ("script", "style"):
                assert len(re.findall(fr"<{tag}\b", html)) == 1
                body = re.search(fr"<{tag}>(.*?)</{tag}>", html, re.S)[1]
                digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
                assert f"{tag}-src 'sha256-{digest}'" in index.headers["Content-Security-Policy"]
            for copy in ("闲时媒体与语音门禁", "已授权会话", "还没有授权任何会话",
                         "双击微信会话弹出独立小窗", "部分修改需重启微信桥生效", "服务未响应"):
                assert copy in html
            assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write\(|\beval\(", html)
            assert UNTRUSTED not in html
    asyncio.run(check())


def test_config_revision_backup_validation_and_hot_reload(model, monkeypatch):
    b, path = model
    original = path.read_bytes()
    def save(action, **fields):
        return config_io.save(b, path, {"revision": config_io.revision(path.read_bytes()), "action": action, **fields})
    out = save("settings", fields={"ws_token": "", "min_send_interval_sec": 7, "ws_url": "ws://localhost:9012/ws"})
    cfg = json.loads(path.read_bytes())
    assert cfg["ws_token"] == json.loads(original)["ws_token"] and cfg["private_extension"] == {"preserve": [1, 2]}
    assert cfg["ws_token"] not in json.dumps(out) and cfg["ws_url"] != b.c["ws_url"] and out["restart_required"]
    assert path.with_suffix(".json.bak").read_bytes() == original and b.sender.interval == 7
    before = path.read_bytes()
    with pytest.raises(config_io.Conflict):
        config_io.save(b, path, {"action": "owner", "revision": "old"})
    for fields in ({"private_extension": 4}, {"media_idle_sec": -5}, {"ws_url": "file:///a"}, {"quiet_text_input": 1}):
        with pytest.raises(ValueError):
            save("settings", fields=fields)
    assert before == path.read_bytes()
    for action, peer in (("group", "10000001@chatroom"), ("private", "example-peer")):
        save(action, peer=peer, enable=True)
        key = "allowed_groups" if action == "group" else "allowed_private_wxids"
        assert peer in b.c[key]
        save(action, peer=peer, enable=False)
        assert peer not in b.c[key] and b.private_generation[peer] == 1
    save("owner", peer="example-peer", number="4321", enable=True)
    assert "example-peer" not in b.c["owner_wxids"] and json.loads(path.read_bytes())["owner_wxids"]["example-peer"] == 4321
    before = path.read_bytes()
    writer = config_io.private_write
    def fail(target, content, **kwargs):
        if target == path:
            raise OSError("fixture")
        writer(target, content, **kwargs)
    monkeypatch.setattr(config_io, "private_write", fail)
    with pytest.raises(OSError):
        save("settings", fields={"media_idle_sec": 80})
    assert path.read_bytes() == before and b.sender.media_idle_sec != 80


def test_discovery_and_binding(model, tmp_path, monkeypatch):
    import wx_sender
    bridge, path = model
    first = tmp_path / ("wxid_example_2" + "_abcd")
    (first / "db_storage/message").mkdir(parents=True)
    (first / "db_storage/message/message_0.db").write_bytes(bytes(4096))
    monkeypatch.setattr(runtime, "account_folders", lambda extra: [first])
    monkeypatch.setattr(wx_sender, "account_pids", lambda p, **_: ({1}, {}))
    monkeypatch.setattr(wx_sender, "_weixin_parents", lambda: {1: 0})
    item, = dashboard_data.accounts(bridge.c)["items"]
    assert item["account"] == "wxid_example_2" and item["running"]
    assert item["shards"]["message_0.db"] == {"readable": True, "matched": False}
    out = config_io.save(bridge, path, {"action": "bind", "revision": config_io.revision(path.read_bytes())}, item)
    assert out["restart_required"] and out["bot_wxid"] == item["account"]
    assert out["owner_wxids"] == {} and out["active_account"] != item["account"]
    assert runtime.db_root(item["account"], json.loads(path.read_bytes())) == first / "db_storage"


def test_logs_only_publish_safe_labels_and_acl_is_private(tmp_path):
    path = tmp_path / "bridge.log"
    path.write_text("2026-01-01 00:00:00,000 INFO " + UNTRUSTED + "\n"
                    "2026-01-01 00:00:01,000 WARNING OneBot WebSocket 已断开 PRIVATE\n", encoding="utf-8")
    rows = dashboard_data.logs(path, "WARN")
    assert len(rows) == 1 and rows[0]["level"] == "WARN" and "PRIVATE" not in str(rows)
    assert UNTRUSTED not in str(dashboard_data.logs(path, ""))
    file = tmp_path / "dashboard_token"
    assert len(load_token(file)) >= 43 and load_token(file) == file.read_text()
    acl = win32security.GetNamedSecurityInfo(str(file), win32security.SE_FILE_OBJECT,
                win32security.DACL_SECURITY_INFORMATION).GetSecurityDescriptorDacl()
    assert acl.GetAceCount() == 1


def test_numbers_reserved_for_fixed_users_and_delayed_group_map(model):
    bridge, path = model
    first = bridge.ids.first_id
    bridge.ids.reserved.add(first)
    assert bridge.ids.to_num("user", "example-contact") == first + 1
    peer = "10000001@chatroom"
    result = config_io.save(bridge, path, {"action": "group", "peer": peer, "number": "1234", "enable": True,
                                          "revision": config_io.revision(path.read_bytes())})
    assert result["restart_required"] and peer not in bridge.c["allowed_groups"]
    staged = json.loads(path.read_bytes())
    fresh = IdMap(":memory:", staged)
    try:
        assert fresh.to_num("group", peer) == 1234
    finally:
        fresh.db.close()


@pytest.mark.asyncio
async def test_revoking_during_history_read_withholds_result(monkeypatch):
    import threading
    from unittest.mock import AsyncMock
    from .test_wechat_bridge import DeliveryV11Tests, GROUP, USER
    import bridge as module
    b = DeliveryV11Tests().bridge_for()
    user = b.ids.to_num("user", USER)
    group = b.ids.to_num("group", GROUP)
    b.cache[3] = {"message_id": 3, "message_type": "group", "post_type": "message", "user_id": user, "group_id": group}
    started, release = threading.Event(), threading.Event()
    def read(*args):
        started.set()
        assert release.wait(3)
        return "fixture-content"
    monkeypatch.setattr(module, "group_history", read)
    ws = Mock(closed=False, send_json=AsyncMock())
    try:
        await b.start_read(ws, "id", {"message_id": 3, "group_id": group, "user_id": user}, GROUP)
        assert await asyncio.to_thread(started.wait, 3)
        b.private_generation[GROUP] = 1
        release.set()
        await b.read_tasks["history"]
        response = ws.send_json.await_args.args[0]
        assert response["retcode"] == 1403 and response["data"] is None
    finally:
        release.set()
        b.ids.db.close()
        for worker in b.read_workers.values():
            worker.shutdown()


def test_windows_probe_uses_read_only_enumerator(model, monkeypatch):
    import wx_sender
    b, _ = model
    b.reader.root = Path("fixture")
    b.reader.unique_title = lambda peer: "example-title"
    c = {**b.c, "owner_wxids": {"example-owner": 123}}
    probe = Mock(return_value=(True, {"example-title": [True]}))
    monkeypatch.setattr(wx_sender, "status_windows", probe)
    row, = dashboard_data.windows(c, b.reader)["items"]
    assert row["state"] == "open" and "example-owner" in row["label"]
    probe.assert_called_once_with(b.reader.root, {"example-title"})


@pytest.mark.asyncio
async def test_group_media_is_dropped_when_revoked_during_packing(monkeypatch):
    import threading
    import time
    from unittest.mock import AsyncMock
    from .test_wechat_bridge import DeliveryV11Tests, GROUP, USER
    import bridge as module
    from wx_reader import MessageRow
    entered, release = threading.Event(), threading.Event()
    committed = asyncio.Event()
    def pack(image):
        if image is not None:
            entered.set()
            assert release.wait(3)
        return []
    reader = Mock(names={}, owners={}, cards={}, display_name=lambda peer, *args: peer)
    row = MessageRow("example-source", GROUP, USER, int(time.time()), "fixture", image=Path("example.png"))
    reader.poll.return_value = ([row], committed.set)
    b = DeliveryV11Tests().bridge_for(reader=reader)
    b.ws = Mock(closed=False, send_json=AsyncMock())
    monkeypatch.setattr(module, "pack_images", pack)
    monkeypatch.setattr(module.wx_media, "cleanup_media", lambda: None)
    task = asyncio.create_task(b.poll())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        b.c = {**b.c, "allowed_groups": []}
        b.private_generation[GROUP] = 1
        release.set()
        await asyncio.wait_for(committed.wait(), 3)
        b.ws.send_json.assert_not_awaited()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        b.ids.db.close()


@pytest.mark.asyncio
async def test_retired_write_routes_and_windows_get_are_absent(model):
    b, _ = model
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        auth = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
        async def post(route, data):
            return await client.post("/api/" + route, headers=auth, json=data)
        for route in ("acl", "reload", "config"):
            assert (await post(route, {})).status in (404, 405)
        assert (await client.get("/api/windows", headers=auth)).status == 404


def test_text_quiet_switches(monkeypatch):
    import wx_desktop as desktop
    monkeypatch.setattr(desktop, "_keyboard_idle", lambda seconds: False)
    monkeypatch.setattr(desktop, "_notification_blocked", lambda: "fullscreen_window")
    assert not desktop.text_quiet({})
    assert desktop.text_quiet({"quiet_text_input": True})
    assert desktop.text_quiet({"quiet_text_fullscreen": True})


def test_signed_endpoint_hidden_and_blank_preserves_it(model):
    b, path = model
    c = json.loads(path.read_bytes())
    c["ws_url"] += "?signature=fixture-endpoint-value"
    path.write_text(json.dumps(c))
    raw = path.read_bytes()
    result = config_io.public_config(c, raw, b)
    assert result["private_url"] and not result["ws_url"] and "fixture-endpoint-value" not in json.dumps(result)
    config_io.save(b, path, {"action": "settings", "revision": config_io.revision(raw), "fields": {"ws_url": ""}})
    assert json.loads(path.read_bytes())["ws_url"] == c["ws_url"]


def test_owner_number_has_no_previous_numeric_alias(tmp_path):
    cfg = {"bot_wxid": "example-bot", "bot_self_id": 51, "allowed_groups": [], "owner_wxids": {}}
    path = tmp_path / "ids.db"
    ids = IdMap(path, cfg)
    old = ids.to_num("user", "example-owner")
    ids.db.close()
    cfg["owner_wxids"] = {"example-owner": 52}
    ids = IdMap(path, cfg)
    try:
        assert ids.to_wxid("user", 52) == "example-owner" and ids.to_wxid("user", old) is None
    finally:
        ids.db.close()


@pytest.mark.asyncio
async def test_workbench_routes(model, monkeypatch):
    b, path = model
    b.dashboard_selfcheck = lambda: {"database": True, "ffmpeg": True}
    token = load_token(runtime.DATA / "dashboard_token")
    h = {**HEADERS, "X-WeChatBridge-Token": token}
    candidate = {"id": "fixture-selector", "label": "fixture", "nickname": "", "data_dir": "fixture",
                 "db_ok": True, "key_ok": False, "active": False, "last_seen": None,
                 "account": b.c["bot_wxid"], "folder": "fixture"}
    monkeypatch.setattr(dashboard_data, "accounts", lambda *args, **kwargs: {
        "items": [candidate], "weixin_running": True, "pids": [1]})
    monkeypatch.setattr(dashboard_data, "windows", lambda *args: {"fresh": True, "items": []})
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        async def post(route, body, code=200):
            if route.startswith("whitelist/") or route in ("accounts/bind", "settings"):
                body = dict(body, revision=config_io.revision(path.read_bytes()))
            response = await client.post("/api/" + route, headers=h, json=body)
            assert response.status == code
            return await response.json()
        async def get(route):
            response = await client.get("/api/" + route, headers=h)
            assert response.status == 200
            return await response.json()
        for route in ("accounts", "accounts/scan"):
            data = await (get(route) if route == "accounts" else post(route, {}))
            assert data["items"][0]["id"] == candidate["id"]
        await post("accounts/bind", {"id": candidate["id"]}, 409)
        candidate["key_ok"] = True
        await post("accounts/bind", {"id": candidate["id"]})
        await post("selfcheck", {})
        assert (await get("status"))["readiness"]["sqlite"]["state"] == "unknown"
        b.health.snapshot_at = __import__("time").monotonic()
        assert (await get("status"))["readiness"]["sqlite"]["state"] == "ok"
        assert (await post("pause", {}))["pause_remaining_sec"] > 0
        assert (await post("resume", {}))["pause_remaining_sec"] == 0
        assert (await get("contacts?type=group&limit=200"))["items"] == []
        assert "items" in await get("logs?after=0")
        peer = {"id": "10000003@chatroom", "type": "group", "name": "fixture", "onebot_id": ""}
        await post("whitelist/add", peer)
        await post("whitelist/add", peer, 409)
        for value in ("84321", ""):
            await post("whitelist/map", {"id": peer["id"], "onebot_id": value})
            assert (await get("whitelist"))["items"][0]["onebot_id"] == value
        assert (await post("windows/refresh", {}))["ok"]
        await post("whitelist/remove", {"id": peer["id"]})
        assert not (await get("whitelist"))["items"]
        config_io.save(b, path, {"action": "owner", "peer": "example-owner", "number": 8123,
                                 "enable": True, "revision": config_io.revision(path.read_bytes())})
        for value in ("8124", ""):
            await post("whitelist/map", {"id": "example-owner", "onebot_id": value})
            assert (await get("whitelist"))["owner"]["onebot_id"] == value
        assert json.loads(path.read_bytes())["owner_wxids"]["example-owner"] == 8123
        secret = json.loads(path.read_bytes())["ws_token"]
        result = await post("settings", {"changes": {"ws_url": "ws://localhost:9811", "send_interval_ms": 750,
                                                     "token": "", "pause_on_lock": True}})
        assert result["restart_required"] == ["ws_url"]
        data = await get("settings")
        assert data["values"]["token_set"] and secret not in json.dumps(data)
        assert b.sender.interval == 0.75 and b.c["pause_on_lock"]
        saved = json.loads(path.read_bytes())
        assert saved["ws_token"] == secret and saved["private_extension"] == {"preserve": [1, 2]}
        login = await client.post("/api/login", headers=HEADERS, json={"token": token})
        cookie = next(iter(login.cookies.values()))
        proof = (await login.json())["proof"]
        both = {"Cookie": cookie.key + "=" + cookie.value, "X-Console-Session": proof}
        async with TestClient(TestServer(dashboard_app(b, 24562))) as other:
            headers = {"Host": "127.0.0.1:24562", **both, "Cookie": f"wechat_console_24562={cookie.value}"}
            assert (await other.get("/api/status", headers=headers)).status == 401
        assert (await client.post("/api/logout", headers={**HEADERS, **both}, json={})).status == 200
        assert (await client.get("/api/status", headers={**HEADERS, **both})).status == 401


@pytest.mark.parametrize("action", [None, "whitelist/unknown"])
def test_invalid_action_preserves_existing_mapping(model, action):
    bridge, path = model
    cfg = json.loads(path.read_bytes())
    cfg.update(allowed_private_wxids=["example-peer"], private_ids={"example-peer": 42})
    before = json.dumps(cfg).encode()
    path.write_bytes(before)
    with pytest.raises(ValueError):
        config_io.save(bridge, path, {"action": action, "revision": config_io.revision(before), "id": "example-peer"})
    assert path.read_bytes() == before


def test_invalid_log_timestamp_is_skipped_without_losing_next_record(tmp_path):
    path = tmp_path / "bridge.log"
    path.write_text("2020-02-31 08:05:00,100 ERROR broken\n2020-02-29 08:05:10,000 INFO ok\n")
    assert [item["level"] for item in dashboard_data.logs(path, "")] == ["INFO"]


def test_account_discovery_takes_one_process_snapshot(tmp_path, monkeypatch):
    import wx_sender

    folders = [tmp_path / name for name in ("one", "two", "three")]
    monkeypatch.setattr(runtime, "account_folders", lambda _: folders)
    monkeypatch.setattr(wx_sender, "_weixin_parents", Mock(return_value={9: 0}))
    monkeypatch.setattr(wx_sender, "_restart_manager_pids", lambda _: {9})
    assert len(dashboard_data.accounts({})["items"]) == 3
    wx_sender._weixin_parents.assert_called_once()


def test_manual_pause_masks_voice_reason_and_ready_flag():
    import time

    state = DashboardState()
    state.paused_until = time.monotonic() + 60
    view = state.status({"can_send_voice": True, "wx_voice_gate_reason": "idle"}, time.monotonic())
    assert not view["can_send_voice"]
    assert view["wx_voice_gate_reason"] == "manual_pause"


def test_config_revision_always_describes_the_returned_fields(model, monkeypatch):
    bridge, path = model
    saved = []
    write = config_io.private_write

    def concurrent_write(target, content, **options):
        write(target, content, **options)
        if target == path:
            saved.append(content)
            other = dict(json.loads(content), media_idle_sec=99)
            write(path, json.dumps(other).encode())

    monkeypatch.setattr(config_io, "private_write", concurrent_write)
    request = dict(action="settings", fields={"media_idle_sec": 50}, revision=config_io.revision(path.read_bytes()))
    view = config_io.save(bridge, path, request)
    assert view["media_idle_sec"] == 50 and view["revision"] == config_io.revision(saved[0])
    with pytest.raises(config_io.Conflict):
        config_io.save(bridge, path, dict(request, revision=view["revision"]))
    assert json.loads(path.read_bytes())["media_idle_sec"] == 99


@pytest.mark.asyncio
async def test_same_folder_different_parents(model, monkeypatch, tmp_path):
    b, path = model
    b.c.update(xwechat_files_dir=str(tmp_path / "old"), account_folder="fixture")
    b.reader.root = tmp_path / "old" / "fixture" / "db_storage"
    path.write_text(json.dumps(dict(b.c, xwechat_files_dir=str(tmp_path / "new"))))
    def accounts(*args, **kwargs):
        return {"items": [dict(id=name, label=name, nickname="", data_dir="", db_ok=True,
                               key_ok=True, last_seen=None, account=b.c["bot_wxid"],
                               parent=str(tmp_path / name), folder="fixture") for name in ("old", "new")]}
    monkeypatch.setattr(dashboard_data, "accounts", accounts)
    headers = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        rows = (await (await client.get("/api/accounts", headers=headers)).json())["items"]
        assert [(r["active"], r["pending"]) for r in rows] == [(True, False), (False, True)]
        assert not (await (await client.get("/api/contacts", headers=headers)).json())["available"]


@pytest.mark.parametrize("url", [r"ws://host\bad", "ws://bad..host", "ws://999.0.0.1", "ws://host:99999"])
def test_invalid_ws_host(url):
    with pytest.raises(config_io.InvalidEndpoint):
        config_io.validate_settings({"ws_url": url}, {"ws_url"})


@pytest.mark.parametrize("code", [5, 32, 33, 1175, 1176])
@pytest.mark.asyncio
async def test_busy_config_returns_conflict(model, monkeypatch, code):
    import ctypes
    b, path = model
    raw = path.read_bytes()
    headers = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
    original = config_io.private_write
    def busy(target, *args, **kwargs):
        if target == path:
            raise ctypes.WinError(code)
        return original(target, *args, **kwargs)
    monkeypatch.setattr(config_io, "private_write", busy)
    async with TestClient(TestServer(dashboard_app(b, 24561))) as client:
        response = await client.post("/api/settings", headers=headers, json={
            "revision": config_io.revision(raw), "changes": {"media_idle_sec": 71}})
        assert response.status == 409
        assert (await response.json())["error"] == "配置文件正被占用，请稍后重试。"
        assert path.read_bytes() == raw
