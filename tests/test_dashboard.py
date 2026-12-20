import asyncio
from time import monotonic
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import runtime
from dashboard_auth import load_token
import pytest


@pytest.mark.parametrize("method,path,headers,body,code", [
    ("GET", "/", {}, None, 200),
    ("GET", "/anything", {}, None, 404),
    ("GET", "/api/status", {"Host": "localhost:24561"}, None, 200),
    ("GET", "/api/status", {"Host": "127.0.0.1:23200"}, None, 403),
    ("GET", "/api/status", {"Host": "other.example:24561", "X-Forwarded-Host": "127.0.0.1:24561"}, None, 403),
    ("POST", "/api/pause", {"Origin": None}, {}, 403),
    ("POST", "/api/pause", {"Origin": "null"}, {}, 403),
    ("POST", "/api/pause", {"Origin": "http://other.example:24561"}, {}, 403),
    ("POST", "/api/pause", {"Content-Type": "text/plain"}, {}, 403),
    ("POST", "/api/pause", {"X-WeChatBridge-Action": None}, {}, 403),
    ("POST", "/api/pause", {}, [], 400),
    ("POST", "/api/pause", {}, {}, 200),
])
def test_http_security(method, path, headers, body, code):
    from dashboard import DashboardState, dashboard_app

    async def run():
        state = DashboardState()
        bridge = SimpleNamespace(dashboard=state, health=SimpleNamespace(changed=asyncio.Event(), snapshot={}, snapshot_at=None))
        async with TestClient(TestServer(dashboard_app(bridge, 24561))) as client:
            actual = {"Host": "127.0.0.1:24561", "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
            if method == "POST":
                actual.update({"Origin": "http://127.0.0.1:24561",
                               "X-WeChatBridge-Action": "1", "Content-Type": "application/json"})
            actual.update(headers)
            response = await client.request(method, path, headers={
                key: value for key, value in actual.items() if value is not None
            }, json=body)
            assert response.status == code
            assert response.headers["X-Frame-Options"] == "DENY"
            csp = response.headers["Content-Security-Policy"]
            assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
            assert "'unsafe-inline'" not in csp and "Access-Control-Allow-Origin" not in response.headers
            assert bool(state.pause_remaining()) == (code == 200 and method == "POST")

    asyncio.run(run())


def test_duplicate_origin_is_rejected():
    from dashboard import DashboardState, dashboard_app

    async def run():
        bridge = SimpleNamespace(dashboard=DashboardState())
        async with TestClient(TestServer(dashboard_app(bridge, 24561))) as client:
            headers = CIMultiDict([("Host", "127.0.0.1:24561"),
                                   ("Origin", "http://127.0.0.1:24561"), ("Origin", "null"),
                                   ("X-WeChatBridge-Action", "1")])
            response = await client.post("/api/pause", headers=headers, json={})
            assert response.status == 403
            assert bridge.dashboard.pause_remaining() == 0

    asyncio.run(run())


def test_missing_input_sensor_reports_unavailable_unless_locked(monkeypatch):
    import wx_desktop

    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", None)
    for reason, expected in ((None, "sensor_unavailable"), ("screen_locked", "screen_locked")):
        monkeypatch.setattr(wx_desktop, "_notification_blocked", lambda: reason)
        status = wx_desktop.status_input(120, include_gate_reason=True)
        assert status["media_gate_reason"] == expected and not status["can_send_media"]


@pytest.mark.asyncio
async def test_status_throttles_probes_and_reports_four_virtual_mic_states():
    from dashboard import DashboardState, dashboard_app

    probes = []
    health = SimpleNamespace(changed=SimpleNamespace(set=lambda: probes.append(1)),
                             snapshot_at=time.monotonic(), snapshot={})
    bridge = SimpleNamespace(dashboard=DashboardState(), health=health)
    headers = {"X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token"),
               "Host": "127.0.0.1:24561"}
    async with TestClient(TestServer(dashboard_app(bridge, 24561))) as client:
        for ready, reason, expected, detail in (
            (None, None, "unknown", "待检测"),
            (True, "idle", "ok", "就绪 · 闲时可发私聊与点播群语音"),
            (False, "virtual_mic_unbound", "warn", "未绑定 · 请在系统声音设置将微信输入设为虚拟麦"),
            (False, "virtual_mic_unavailable", "fail", "未就绪 · 语音将自动改发文字"),
        ):
            health.snapshot.update(virtual_mic=ready, wx_voice_gate_reason=reason)
            response = await client.get("/api/status", headers=headers)
            assert response.status == 200
            assert (await response.json())["readiness"]["virtual_mic"] == {"state": expected, "detail": detail}
        assert len(probes) == 1
        health.snapshot_at -= 3
        response = await client.get("/api/status", headers=headers)
        assert response.status == 200
        assert len(probes) == 2


def test_pause_and_restore_preserve_base_gate_and_sanitize_status():
    from dashboard import DashboardState, dashboard_app

    async def run():
        state = DashboardState()
        probes = []
        health = SimpleNamespace(changed=SimpleNamespace(set=lambda: probes.append(1)),
                                 snapshot_at=time.monotonic(),
                                 snapshot={"media_gate_reason": "screen_locked", "can_send_media": False,
                                           "windows": [{"label": "wxid_example_14", "state": "open"}],
                                           "private_acl": {"example": "wxid_example_14"}})
        bridge = SimpleNamespace(dashboard=state, health=health,
                                 dashboard_selfcheck=lambda: {"window": None})
        headers = {"X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token"),
                   "Host": "127.0.0.1:24561", "Origin": "http://127.0.0.1:24561",
                   "X-WeChatBridge-Action": "1"}
        async with TestClient(TestServer(dashboard_app(bridge, 24561))) as client:
            for _ in range(24):
                state.record("in", "image", 0, 0)
            state.record("in", "wxid_example_14", 0, "wxid_example_14")
            assert not probes and not state.watching()
            response = await client.post("/api/pause", headers=headers, json={})
            assert 899 <= (await response.json())["pause_remaining_sec"] <= 900
            response = await client.get("/api/status", headers=headers)
            data = await response.json()
            assert state.watching() and len(probes) == 2
            assert data["media_gate_reason"] == "manual_pause" and not data["can_send_media"]
            assert len(data["events"]) == 20 and "wxid_example_14" not in str(data)
            assert data["windows"] == [{"id": 1, "state": "open"}]
            response = await client.post("/api/resume", headers=headers, json={})
            assert (await response.json())["pause_remaining_sec"] == 0
            response = await client.get("/api/status", headers=headers)
            assert (await response.json())["media_gate_reason"] == "screen_locked"
            health.snapshot.update(media_gate_reason="idle", can_send_media=True, wechat_alive=True)
            health.snapshot_at -= 10
            response = await client.get("/api/status", headers=headers)
            stale = await response.json()
            assert stale["wechat_alive"] is None and stale["readiness"]["weixin"]["state"] == "unknown"
            assert stale["media_gate_reason"] == "unknown" and not stale["can_send_media"]
            response = await client.post("/api/selfcheck", headers=headers, json={})
            assert response.status == 200 and await response.json() == {"window": None}
            assert len(probes) >= 2

    asyncio.run(run())


def test_dashboard_disabled_by_default_and_bound_to_ipv4_loopback(monkeypatch):
    from dashboard import serve_dashboard

    async def run():
        bound = []
        loop = asyncio.get_running_loop()
        create_server = loop.create_server

        async def observed(protocol_factory, host, port, **kwargs):
            bound.append((host, port))
            return await create_server(protocol_factory, host, 0, **kwargs)

        monkeypatch.setattr(loop, "create_server", observed)
        bridge = SimpleNamespace(c={}, dashboard=None)
        async with serve_dashboard(bridge):
            assert not bound
        bridge.c = {"dashboard": {"enabled": True, "port": 24561}}
        async with serve_dashboard(bridge):
            assert bound == [("127.0.0.1", 24561)]

    asyncio.run(run())


@pytest.mark.parametrize("requested", [False, True])
def test_manual_pause_preserves_text_and_never_materializes_image(monkeypatch, requested):
    from dashboard import DashboardState
    from .bridge_fixtures import peer_key, send_request
    from .test_wechat_bridge import DeliveryV11Tests, GROUP
    import bridge as bridge_module

    async def run():
        bridge = DeliveryV11Tests().bridge_for(sent=True)
        bridge.dashboard = DashboardState()
        bridge.dashboard.paused_until = monotonic() + 10
        bridge.inbound[peer_key(bridge, GROUP)] = monotonic()
        monkeypatch.setattr(bridge_module.wx_desktop, "check_send_idle", lambda *args: (True, "idle"))
        deliver = AsyncMock(side_effect=AssertionError("paused images must never reach delivery"))
        monkeypatch.setattr(bridge, "deliver_images", deliver)
        text = {"type": "text", "data": {"text": "synthetic message"}}
        image = {"type": "image", "data": {"file": "base64://AAAA", "dsh_requested_image": requested}}
        try:
            receipt = await bridge.send_action(send_request(bridge, GROUP, [text, image]))
            assert receipt["retcode"] == 0 and receipt["data"]["wx_partial_delivery"]
            assert receipt["data"].get("dsh_requested_image_deferred") == ("manual_pause" if requested else None)
            sent = [call.args[2] for call in bridge.sender.send.await_args_list]
            assert sent[0] == "synthetic message"
            assert len(sent) == 1 + requested
            if requested:
                assert "已暂停发图" in sent[1]
            assert not deliver.called
        finally:
            bridge.ids.db.close()

    asyncio.run(run())
