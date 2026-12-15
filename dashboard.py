import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import logging
import math
from pathlib import Path
import re
import time

from aiohttp import web
import runtime
import dashboard_config as config_io
import dashboard_data
from dashboard_auth import Sessions, load_token


HOST = "127.0.0.1"
ACTION_HEADER = "X-WeChatBridge-Action"
PAYLOAD = web.RequestKey("payload", dict) if hasattr(web, "RequestKey") else "payload"
SNAPSHOT_TTL = 6
KINDS = frozenset({"text", "image", "voice", "video", "file", "card", "pat", "recall", "message", "forward", "notice"})
GATE_REASONS = frozenset({
    "idle", "manual_pause", "screen_locked", "input_active", "sensor_unavailable", "display_required",
    "gamepad_active", "audio_playing", "fullscreen_window", "fullscreen_d3d", "presentation_mode",
    "notification_check_error", "input_check_error", "power_check_error", "gamepad_check_error",
    "audio_check_error", "foreground_check_error", "unknown",
})
STATUS_FIELDS = ("updated_at", "ws_reconnects", "ws_attempts", "last_decrypt_at",
                 "account_pids", "idle_sec", "media_idle_sec")


def virtual_mic_readiness(ready, reason):
    if reason is None:
        state, detail = "unknown", "待检测"
    elif ready:
        state, detail = "ok", "就绪 · 闲时可发私聊与点播群语音"
    elif reason == "virtual_mic_unbound":
        state, detail = "warn", "未绑定 · 请在系统声音设置将微信输入设为虚拟麦"
    else:
        state, detail = "fail", "未就绪 · 语音将自动改发文字"
    return {"state": state, "detail": detail}


class DashboardState:
    def __init__(self):
        self.paused_until = self.watch_until = 0.0
        self.counter_date = None
        self.counts = {"in": 0, "out": 0}
        self.events = deque(maxlen=20)

    def pause_remaining(self):
        return max(0, math.ceil(self.paused_until - time.monotonic()))

    def watching(self):
        return time.monotonic() < self.watch_until

    def record(self, direction, kind, started, result):
        if direction in ("in", "out") and kind in KINDS and type(result) is int and 0 <= result < 2000:
            today = time.localtime()[:3]
            if self.counter_date != today:
                self.counter_date = today
                self.counts = {"in": 0, "out": 0}
            self.counts[direction] += 1
            self.events.append({"at": int(time.time()), "direction": direction, "kind": kind,
                                "elapsed_ms": round(max(0.0, time.monotonic() - started) * 1000),
                                "result": result})

    def status(self, snapshot, snapshot_at):
        paused = self.pause_remaining()
        fresh = snapshot_at is not None and time.monotonic() - snapshot_at <= SNAPSHOT_TTL
        reason = snapshot.get("media_gate_reason", "unknown") if fresh else "unknown"
        if reason not in GATE_REASONS:
            reason = "gate_check_error" if isinstance(reason, str) and reason.endswith("_check_error") else "unknown"
        return {**{key: snapshot.get(key) for key in STATUS_FIELDS},
                "wechat_alive": snapshot.get("wechat_alive") if fresh else None,
                "screen_locked": snapshot.get("screen_locked") if fresh else None,
                "can_send_voice": fresh and not paused and snapshot.get("can_send_voice") is True,
                "wx_voice_gate_reason": ("manual_pause" if paused else
                                         snapshot.get("wx_voice_gate_reason", "unknown") if fresh else "unknown"),
                "can_send_media": not paused and reason == "idle" and snapshot.get("can_send_media") is True,
                "media_gate_reason": "manual_pause" if paused else reason,
                "pause_remaining_sec": paused,
                "windows": [{"state": item["state"]} for item in snapshot.get("windows", ())
                            if item["state"] in ("open", "minimized", "missing")],
                "events": list(self.events)}


def dashboard_app(bridge, port):
    host = f"{HOST}:{port}"
    hosts = {host, f"localhost:{port}"}
    state = bridge.dashboard
    sessions = Sessions(load_token(runtime.DATA / "dashboard_token"))
    cookie = f"wechat_console_{port}"
    path = runtime.ROOT / "config.json"
    page = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    csp = ["default-src 'none'", "frame-ancestors 'none'", "base-uri 'none'", "form-action 'none'", "connect-src 'self'"]
    for tag, directive in (("script", "script-src"), ("style", "style-src")):
        content = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)[1]
        digest = base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()
        csp.append(f"{directive} 'sha256-{digest}'")

    checks = {}
    last_windows = {}
    checked_at = None
    settings_keys = {"ws_url": "ws_url", "self_id": "bot_self_id", "token": "ws_token",
                     "media_idle_sec": "media_idle_sec", "avoid_fullscreen": "quiet_text_fullscreen",
                     "pause_on_lock": "pause_on_lock", "send_interval_ms": "min_send_interval_sec"}
    payload_keys = {"/api/login": {"token"}, "/api/accounts/bind": {"id"},
                    "/api/settings": {"changes"}, "/api/whitelist/add": {"id", "type", "name", "onebot_id"},
                    "/api/whitelist/map": {"id", "onebot_id"}, "/api/whitelist/remove": {"id"}}

    @web.middleware
    async def protect(request, handler):
        try:
            headers = request.headers
            supplied = headers.getall("Host", [])
            if len(supplied) != 1 or supplied[0] not in hosts:
                raise web.HTTPForbidden()
            origin = f"http://{supplied[0]}"
            origins = headers.getall("Origin", [])
            if origins and origins != [origin]:
                raise web.HTTPForbidden()
            if request.method == "POST":
                if (headers.getall("Origin", []) != [origin] or headers.getall(ACTION_HEADER, []) != ["1"]
                        or len(headers.getall("Content-Type", [])) != 1 or request.content_type != "application/json"):
                    raise web.HTTPForbidden()
            if request.path.startswith("/api/") and request.path not in ("/api/login", "/api/health"):
                tokens = headers.getall("X-WeChatBridge-Token", [])
                if not (len(tokens) == 1 and sessions.authentic(tokens[0])
                        or not tokens and sessions.valid(request.cookies.get(cookie), headers.get('X-Console-Session'))):
                    raise web.HTTPUnauthorized()
            if request.method == "POST":
                try:
                    body = await request.json()
                except (LookupError, ValueError):
                    raise web.HTTPBadRequest() from None
                if not isinstance(body, dict) or (request.path not in ("/api/config", "/api/acl") and body.keys() - payload_keys.get(request.path, set())):
                    raise web.HTTPBadRequest()
                request[PAYLOAD] = body
            response = await handler(request)
        except config_io.Conflict as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (ValueError, TypeError, OverflowError):
            return web.json_response({"error": "输入或本地配置无效，请核对编号、映射及必填字段。"}, status=400)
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

    async def health(request):
        return web.json_response({"ok": True})

    async def login(request):
        if not sessions.authentic(request[PAYLOAD].get("token")):
            raise web.HTTPUnauthorized()
        session = sessions.issue()
        response = web.json_response({"ok": True, "proof": sessions.proof(session)})
        response.set_cookie(cookie, session, path="/api/", httponly=True, samesite="Strict", max_age=28800)
        return response

    async def logout(request):
        sessions.active.pop(request.cookies.get(cookie), None)
        response = web.json_response({"ok": True})
        response.del_cookie(cookie, path="/api/")
        return response

    async def configuration(request):
        if request.method == "GET":
            cfg, raw = config_io.load(path)
            return web.json_response(config_io.public_config(cfg, raw, bridge))
        body = request[PAYLOAD]
        candidate = None
        if body.get("action") == "bind":
            cfg, _ = config_io.load(path)
            discovered = await asyncio.to_thread(dashboard_data.accounts, cfg, for_binding=True)
            matches = [row for row in discovered["items"] if row["selector"] == body.get("selector")]
            if len(matches) != 1:
                raise ValueError("请重新发现账号")
            candidate = matches[0]
        return web.json_response(config_io.save(bridge, path, body, candidate))

    async def acl(request):
        cfg, raw = config_io.load(path)
        body = request[PAYLOAD]
        if body.get("revision") != config_io.revision(raw) or bridge.ids is None or cfg["bot_wxid"] != bridge.c["bot_wxid"]:
            raise config_io.Conflict("请刷新或重启至目标账号")
        status = body.get("status")
        peer = config_io.peer_id(body.get("peer"), False)
        if status not in ("approved", "ignored", "pending") or peer in bridge.c["owner_wxids"]:
            raise ValueError("动态授权状态无效")
        with bridge.ids.db:
            changed = bridge.ids.db.execute("UPDATE private_acl SET status=?, notified_at=0, updated_at=? "
                "WHERE wxid=? AND status=?", (status, int(time.time()), peer, body.get("before"))).rowcount
            if not changed:
                raise config_io.Conflict("授权记录已有变化，请刷新")
        bridge.private_generation[peer] = bridge.private_generation.get(peer, 0) + 1
        for window in tuple(bridge.inbound):
            if window[0] == "private" and bridge.peer(*window) == peer:
                bridge.inbound.pop(window, None)
        bridge.health.changed.set()
        return web.json_response(config_io.public_config(cfg, raw, bridge))

    async def reload_config(request):
        cfg, raw = config_io.load(path)
        config_io.validate(cfg)
        config_io.verify_ids(bridge, cfg)
        config_io.apply_live(bridge, cfg)
        return web.json_response(config_io.public_config(cfg, raw, bridge))

    async def accounts(request):
        cfg, _ = config_io.load(path)
        rows = await asyncio.to_thread(dashboard_data.accounts, cfg)
        for row in rows["items"]:
            row["active"] = (bridge.reader is not None and row["account"] == bridge.c.get("bot_wxid")
                             and row["folder"] == (bridge.c.get("account_folder") or row["folder"]))
        rows["items"] = [{k: row[k] for k in ("id", "label", "nickname", "data_dir", "db_ok", "key_ok", "last_seen", "active")}
                         for row in rows["items"]]
        return web.json_response(rows)

    async def bind(request):
        cfg, raw = config_io.load(path)
        rows = await asyncio.to_thread(dashboard_data.accounts, cfg, for_binding=True)
        row = next((r for r in rows["items"] if r["id"] == request[PAYLOAD].get("id")), None)
        if not row or not row["key_ok"]:
            raise config_io.Conflict("账号或密钥尚未就绪")
        config_io.save(bridge, path, {"action": "bind", "revision": config_io.revision(raw)}, row)
        return web.json_response({"ok": True, "restart_required": ["account"]})

    async def settings(request):
        cfg, raw = config_io.load(path)
        view = config_io.public_config(cfg, raw, bridge)
        mode = {key: "restart" if field in config_io.COLD else "hot" for key, field in settings_keys.items()}
        if request.method == "GET":
            values = {key: view[field] for key, field in settings_keys.items() if key != "token"}
            values["send_interval_ms"] = round(values["send_interval_ms"] * 1000)
            values["token_set"] = view["has_token"]
            return web.json_response({"values": values, "apply": mode})
        changes = request[PAYLOAD].get("changes")
        if not isinstance(changes, dict) or changes.keys() - settings_keys.keys():
            raise ValueError("设置字段无效")
        fields = {settings_keys[key]: val for key, val in changes.items()}
        if "send_interval_ms" in changes:
            value = changes["send_interval_ms"]
            if type(value) is not int or not 0 <= value <= 86400000:
                raise ValueError("发送间隔无效")
            fields["min_send_interval_sec"] = value / 1000
        config_io.save(bridge, path, {"action": "settings", "fields": fields, "revision": view["revision"]})
        saved, _ = config_io.load(path)
        return web.json_response({"restart_required": [key for key in changes if mode[key] == "restart"
                                   and cfg.get(settings_keys[key]) != saved.get(settings_keys[key])]})

    async def whitelist(request):
        cfg, raw = config_io.load(path)
        if request.method == "POST":
            saved = config_io.save(bridge, path, {**request[PAYLOAD], "action": request.path[len("/api/"):],
                                           "revision": config_io.revision(raw)})
            return web.json_response({"ok": True, "restart_required": saved["restart_required"]})
        names = getattr(bridge.reader, "names", {}) if cfg["bot_wxid"] == bridge.c["bot_wxid"] else {}
        def entry(peer, number, kind):
            return {"id": peer, "name": names.get(peer) or cfg.get("console_names", {}).get(peer) or peer,
                    "type": kind, "onebot_id": str(number) if number else "",
                    "window": last_windows.get((cfg["bot_wxid"], peer)), "window_checked_at": checked_at}
        defaults = cfg.get("console_owner_defaults", {})
        owners = [entry(peer, None if defaults.get(peer) == n else n, "private")
                  for peer, n in cfg["owner_wxids"].items()]
        rows = [entry(peer, cfg.get("group_ids", {}).get(peer), "group") for peer in cfg["allowed_groups"]]
        rows.extend(entry(peer, cfg.get("private_ids", {}).get(peer), "private") for peer in config_io.approved_contacts(cfg, bridge))
        return web.json_response({"owner": owners[0] if owners else None, "items": owners[1:] + rows,
                                  "checked_at": checked_at})

    async def contacts(request):
        page = int(request.query.get("page", "1"))
        if page < 1:
            raise ValueError("无效页码")
        cfg, _ = config_io.load(path)
        if bridge.reader is None or cfg["bot_wxid"] != bridge.c["bot_wxid"]:
            raise web.HTTPNotFound()
        kind = request.query.get("type", "all")
        limit = int(request.query.get("limit", 30))
        if kind not in ("all", "group", "private") or not 1 <= limit <= 200:
            raise ValueError("查询范围无效")
        return web.json_response(dashboard_data.contacts(bridge, request.query.get("q", ""), page, kind, limit))

    async def logs(request):
        level = request.query.get("level", "")
        if level not in ("", "INFO", "WARN", "ERROR"):
            raise ValueError("无效日志级别")
        rows = await asyncio.to_thread(dashboard_data.logs, runtime.LOGS / "bridge.log", level)
        after = int(request.query.get("after", 0))
        return web.json_response({"items": [row for row in rows if row["seq"] > after]})

    async def windows(request):
        nonlocal checked_at
        state.watch_until = time.monotonic() + 5
        bridge.health.changed.set()
        if bridge.reader is None:
            return web.json_response({"ok": True, "fresh": False, "items": []})
        account = bridge.c["bot_wxid"]
        cfg = dict(bridge.c, allowed_private_wxids=config_io.approved_contacts(bridge.c, bridge))
        rows = await asyncio.to_thread(dashboard_data.windows, cfg, bridge.reader)
        checked_at = int(time.time())
        last_windows.clear()
        last_windows.update({(account, r["id"]): r["state"] for r in rows["items"]})
        return web.json_response({**rows, "ok": True})

    async def status(request):
        now = time.monotonic()
        was_watching = now < state.watch_until
        state.watch_until = now + 5
        snapshot, snapshot_at = bridge.health.snapshot, bridge.health.snapshot_at
        age = now - snapshot_at if snapshot_at is not None else math.inf
        if not was_watching or age >= 3.0:
            bridge.health.changed.set()
        view = state.status(snapshot, snapshot_at)
        ws = getattr(bridge, "ws", None)
        view["ws_connected"] = ws is not None and not ws.closed
        reader = getattr(bridge, "reader", None)
        points = getattr(reader, "points", {})
        view.update(cursors=len(points), cursor_latest=max((value[0] for value in points.values()), default=None))
        cfg = getattr(bridge, "c", {})
        acct = cfg.get("bot_wxid", "")
        values = {"weixin": view["wechat_alive"], "sqlite": checks.get("database"),
                  "ffmpeg": checks.get("ffmpeg"), "voice_key": checks.get("voice_key")}
        view["readiness"] = {k: {"state": "unknown" if v is None else "ok" if v else "fail", "detail": ""}
                             for k, v in values.items()}
        view["readiness"]["virtual_mic"] = virtual_mic_readiness(
            snapshot.get("virtual_mic"), snapshot.get("wx_voice_gate_reason") if age <= SNAPSHOT_TTL else None)
        view["account"] = {"masked": "••••" + acct[-4:] if acct else "", "nickname": cfg.get("bot_nickname", "")}
        view["stats"] = {"today_" + k: v if state.counter_date == time.localtime()[:3] else 0
                         for k, v in state.counts.items()}
        return web.json_response(view)

    async def pause(request):
        state.paused_until = time.monotonic() + 15 * 60
        bridge.health.changed.set()
        return web.json_response({"pause_remaining_sec": state.pause_remaining()})

    async def resume(request):
        state.paused_until = 0.0
        bridge.health.changed.set()
        return web.json_response({"pause_remaining_sec": 0})

    async def selfcheck(request):
        bridge.health.changed.set()
        result = await asyncio.to_thread(bridge.dashboard_selfcheck)
        checks.update(result)
        return web.json_response(result)

    app = web.Application(middlewares=[protect], client_max_size=16384)
    app.on_response_prepare.append(secure_headers)
    app.add_routes([web.get("/", index), web.get("/api/health", health),
                    web.post("/api/login", login), web.post("/api/logout", logout),
                    web.post("/api/accounts/scan", accounts), web.post("/api/accounts/bind", bind),
                    web.get("/api/settings", settings), web.post("/api/settings", settings),
                    web.get("/api/whitelist", whitelist), web.post("/api/whitelist/add", whitelist),
                    web.post("/api/whitelist/remove", whitelist), web.post("/api/whitelist/map", whitelist),
                    web.post("/api/windows/refresh", windows), web.get("/api/config", configuration),
                    web.post("/api/config", configuration), web.post("/api/acl", acl),
                    web.post("/api/reload", reload_config), web.get("/api/accounts", accounts),
                    web.get("/api/contacts", contacts), web.get("/api/windows", windows), web.get("/api/logs", logs), web.get("/api/status", status, allow_head=False),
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
