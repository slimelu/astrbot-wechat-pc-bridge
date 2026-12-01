import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import time

from aiohttp import web


HOST = "127.0.0.1"
ACTION_HEADER = "X-WeChatBridge-Action"
SNAPSHOT_TTL = 6
KINDS = frozenset({"text", "image", "voice", "video", "file", "card", "pat", "recall", "message", "forward", "notice"})
GATE_REASONS = frozenset({
    "idle", "manual_pause", "screen_locked", "input_active", "sensor_unavailable", "display_required",
    "gamepad_active", "audio_playing", "fullscreen_window", "fullscreen_d3d", "presentation_mode",
    "notification_check_error", "input_check_error", "power_check_error", "gamepad_check_error",
    "audio_check_error", "foreground_check_error", "unknown",
})
STATUS_FIELDS = ("updated_at", "ws_connected", "ws_reconnects", "ws_attempts", "last_decrypt_at",
                 "account_pids", "idle_sec", "media_idle_sec")


class DashboardState:
    def __init__(self):
        self.paused_until = self.watch_until = 0.0
        self.events = deque(maxlen=20)

    def pause_remaining(self):
        return max(0, math.ceil(self.paused_until - time.monotonic()))

    def watching(self):
        return time.monotonic() < self.watch_until

    def record(self, direction, kind, started, result):
        if direction in ("in", "out") and kind in KINDS and type(result) is int and 0 <= result < 2000:
            self.events.append({"at": int(time.time()), "direction": direction, "kind": kind,
                                "elapsed_ms": round(max(0.0, time.monotonic() - started) * 1000),
                                "result": result})

    def status(self, snapshot, snapshot_at):
        paused = self.pause_remaining()
        fresh = snapshot_at is not None and time.monotonic() - snapshot_at <= SNAPSHOT_TTL
        reason = snapshot.get("media_gate_reason", "unknown") if fresh else "unknown"
        return {**{key: snapshot.get(key) for key in STATUS_FIELDS},
                "can_send_media": not paused and reason == "idle" and snapshot.get("can_send_media") is True,
                "media_gate_reason": "manual_pause" if paused else reason if reason in GATE_REASONS else "unknown",
                "pause_remaining_sec": paused,
                "windows": [{"state": item["state"]} for item in snapshot.get("windows", ())
                            if item["state"] in ("open", "minimized", "missing")],
                "events": list(self.events)}


def dashboard_app(bridge, port):
    host = f"{HOST}:{port}"
    origin = f"http://{host}"
    state = bridge.dashboard
    page = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    csp = ["default-src 'none'", "frame-ancestors 'none'", "base-uri 'none'", "form-action 'none'", "connect-src 'self'"]
    for tag, directive in (("script", "script-src"), ("style", "style-src")):
        content = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)[1]
        digest = base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()
        csp.append(f"{directive} 'sha256-{digest}'")

    @web.middleware
    async def protect(request, handler):
        try:
            headers = request.headers
            if headers.getall("Host", []) != [host]:
                raise web.HTTPForbidden()
            if request.method == "POST":
                if (headers.getall("Origin", []) != [origin] or headers.getall(ACTION_HEADER, []) != ["1"]
                        or len(headers.getall("Content-Type", [])) != 1 or request.content_type != "application/json"):
                    raise web.HTTPForbidden()
                try:
                    body = await request.json()
                except (LookupError, ValueError):
                    raise web.HTTPBadRequest() from None
                if body != {}:
                    raise web.HTTPBadRequest()
            response = await handler(request)
        except web.HTTPException:
            raise
        except Exception:
            logging.warning("微信看板请求失败")
            raise web.HTTPInternalServerError() from None
        return response

    async def secure_headers(request, response):
        response.headers.update({"Content-Security-Policy": "; ".join(csp), "X-Frame-Options": "DENY",
                                 "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    async def index(request):
        return web.Response(text=page, content_type="text/html")

    async def status(request):
        state.watch_until = time.monotonic() + 5
        bridge.health.changed.set()
        return web.json_response(state.status(bridge.health.snapshot, bridge.health.snapshot_at))

    async def pause(request):
        state.paused_until = time.monotonic() + 15 * 60
        return web.json_response({"pause_remaining_sec": state.pause_remaining()})

    async def resume(request):
        state.paused_until = 0.0
        return web.json_response({"pause_remaining_sec": 0})

    async def selfcheck(request):
        bridge.health.changed.set()
        return web.json_response(await asyncio.to_thread(bridge.dashboard_selfcheck))

    app = web.Application(middlewares=[protect], client_max_size=1024)
    app.on_response_prepare.append(secure_headers)
    app.add_routes([web.get("/", index), web.get("/api/status", status, allow_head=False),
                    web.post("/api/selfcheck", selfcheck), web.post("/api/pause", pause), web.post("/api/resume", resume)])
    return app


@asynccontextmanager
async def serve_dashboard(bridge):
    config = bridge.c.get("dashboard")
    if not isinstance(config, dict) or config.get("enabled") is not True:
        yield
        return
    port = config.get("port", 23200)
    if type(port) is not int or not 1 <= port <= 65535:
        logging.warning("微信看板端口配置无效")
        yield
        return
    try:
        runner = web.AppRunner(dashboard_app(bridge, port), access_log=None)
    except (OSError, ValueError, TypeError):
        logging.warning("微信看板页面不可用")
        yield
        return
    await runner.setup()
    try:
        try:
            await web.TCPSite(runner, HOST, port).start()
        except OSError:
            logging.warning("微信看板监听失败")
        yield
    finally:
        await runner.cleanup()
