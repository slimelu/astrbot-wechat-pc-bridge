import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import inspect
import win32api
import win32process
from wx_crypto.reader_snapshot import cache_stats
import logging
import math
import os
from pathlib import Path
import re
import time

from aiohttp import web
import runtime
import dashboard_config as config_io
import dashboard_data
from wx_desktop import GATE_REASONS
from dashboard_auth import Sessions, load_token


HOST = "127.0.0.1"
ACTION_HEADER = "X-WeChatBridge-Action"
PAYLOAD = web.RequestKey("payload", dict) if hasattr(web, "RequestKey") else "payload"
SNAPSHOT_TTL = 6
KINDS = frozenset({"text", "image", "voice", "video", "file", "card", "pat", "recall", "message", "forward", "notice"})
STATUS_FIELDS = ("missing_key_count", "receive_interrupted", "updated_at", "ws_reconnects", "ws_attempts", "last_decrypt_at",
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
        self.started = time.monotonic()
        self.logs = dashboard_data.LogBuffer()

    def pause_remaining(self):
        return max(0, math.ceil(self.paused_until - time.monotonic()))

    def watching(self):
        return time.monotonic() < self.watch_until

    def record(self, direction, kind, started, result, *, code=None, confirm_ms=0, last_error=None):
        if direction in ("in", "out") and kind in KINDS and type(result) is int and 0 <= result < 2000:
            today = time.localtime()[:3]
            if self.counter_date != today:
                self.counter_date = today
                self.counts = {"in": 0, "out": 0}
            self.counts[direction] += 1
            self.events.append({"at": int(time.time()), "direction": direction, "kind": kind,
                                "elapsed_ms": round(max(0.0, time.monotonic() - started) * 1000),
                                "result": result,
                                "code": code if code in ("wx_media_unconfirmed", "wx_media_failed",
                                    "input_busy", "fullscreen_window", "dnd", "fullscreen_wait_expired",
                                    "manual_pause", "window_missing", "foreground_check_error") else None,
                                "confirm_ms": max(0, confirm_ms) if type(confirm_ms) is int else 0,
                                "last_error": last_error if last_error in (
                                    "shards_changed", "OperationalError", "DatabaseError", "ValueError",
                                    "KeyError", "OSError", "PermissionError", "TimeoutError", "SnapshotError"
                                ) else "unknown" if last_error else None})

    def status(self, snapshot, snapshot_at):
        paused = self.pause_remaining()
        fresh = snapshot_at is not None and time.monotonic() - snapshot_at <= SNAPSHOT_TTL
        reason = snapshot.get("media_gate_reason", "unknown") if fresh else "unknown"
        if not isinstance(reason, str) or reason not in GATE_REASONS:
            reason = "gate_check_error" if isinstance(reason, str) and reason.endswith("_check_error") else "unknown"
        voice = snapshot.get("wx_voice_gate_reason") if fresh else None
        if not isinstance(voice, str) or voice not in GATE_REASONS:
            voice = "unknown"
        return {**{key: snapshot.get(key) for key in STATUS_FIELDS},
                "wechat_alive": snapshot.get("wechat_alive") if fresh else None,
                "screen_locked": snapshot.get("screen_locked") if fresh else None,
                "can_send_voice": fresh and not paused and snapshot.get("can_send_voice") is True,
                "wx_voice_gate_reason": "manual_pause" if paused else voice,
                "can_send_media": not paused and reason == "idle" and snapshot.get("can_send_media") is True,
                "media_gate_reason": "manual_pause" if paused else reason,
                "pause_remaining_sec": paused,
                "stale": not fresh,
                "age_sec": round(max(0, time.monotonic()-snapshot_at), 1) if snapshot_at is not None else None,
                "windows": [{"id": i, "state": item["state"] if fresh else "unknown"}
                            for i, item in enumerate(snapshot.get("windows", ()), 1)
                            if item["state"] in ("open", "minimized", "missing")],
                "events": list(self.events)}


def dashboard_app(bridge, port):
    host = f"{HOST}:{port}"
    hosts = {host, f"localhost:{port}"}
    state = bridge.dashboard or DashboardState()
    key_reader = getattr(bridge, "reader", None)
    if key_reader is None:
        # Initial account binding has no active reader yet.
        from wx_reader import Reader
        key_reader = Reader(runtime.DATA, {})
    sessions = Sessions(load_token(runtime.DATA / "dashboard_token"))
    cookie = f"wechat_console_{port}"
    path = runtime.ROOT / "config.json"
    page = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    csp = ["default-src 'none'", "frame-ancestors 'none'", "base-uri 'none'", "form-action 'none'", "connect-src 'self'"]
    for tag, directive in (("script", "script-src"), ("style", "style-src")):
        if len(re.findall(rf"<{tag}\b", page, re.I)) != 1 or re.search(r"\s(?:style|on\w+)\s*=", page, re.I):
            raise ValueError("页面不符合内容安全策略")
        content, = re.findall(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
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

    for route in ("/api/accounts/bind", "/api/settings", "/api/whitelist/add",
                  "/api/whitelist/remove", "/api/whitelist/map"):
        payload_keys[route].add("revision")

    def receipt(saved, applied=(), restart=(), **extra):
        return web.json_response(dict(ok=True, revision=saved["revision"], applied=list(applied),
            restart_required=list(restart), pending_restart=saved["restart_required"], errors=[], **extra))

    def rejected(message, status):
        return web.json_response(dict(ok=False, error=message, errors=[message], applied=[],
                                      restart_required=[]), status=status)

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
                if not isinstance(body, dict) or body.keys() - payload_keys.get(request.path, set()):
                    raise web.HTTPBadRequest()
                request[PAYLOAD] = body
            response = await handler(request)
        except config_io.InvalidEndpoint as exc:
            return rejected(str(exc), 400)
        except config_io.Conflict as exc:
            return rejected(str(exc), 409)
        except (ValueError, TypeError, OverflowError):
            return rejected("输入或本地配置无效，请核对编号、映射及必填字段。", 400)
        except web.HTTPBadRequest:
            return rejected("请检查输入格式。", 400)
        except web.HTTPException:
            raise
        except Exception:
            logging.warning("微信看板请求失败")
            return rejected("操作失败，请核对本机文件权限并刷新。", 500)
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
        cfg, raw = config_io.load(path)
        return web.json_response(config_io.public_config(cfg, raw, bridge))

    def account_path(parent, folder):
        if parent and folder:
            return os.path.normcase(os.path.normpath(os.path.abspath(Path(parent) / folder)))
        return None

    def account_paths(cfg):
        root = getattr(bridge.reader, "root", None)
        active = (account_path(root, "..") if root else
                  account_path(bridge.c.get("xwechat_files_dir"), bridge.c.get("account_folder")))
        pending = account_path(cfg.get("xwechat_files_dir"), cfg.get("account_folder"))
        if pending is None and all(cfg.get(k) == bridge.c.get(k)
                                   for k in ("bot_wxid", "account_folder", "xwechat_files_dir")):
            pending = active
        return active, pending

    async def accounts(request):
        cfg, raw = config_io.load(path)
        rows = await asyncio.wait_for(asyncio.to_thread(dashboard_data.accounts, cfg, key_reader, for_binding=True), 8)
        rows["revision"] = config_io.revision(raw)
        active, pending = account_paths(cfg)
        for row in rows["items"]:
            folder = account_path(row.get("parent"), row["folder"])
            row["active"] = bool(bridge.reader is not None and row["account"] == bridge.c.get("bot_wxid")
                                 and folder and folder == active)
            row["pending"] = bool(not row["active"] and row["account"] == cfg.get("bot_wxid")
                                  and folder and folder == pending)
        rows["items"] = [{k: row[k] for k in ("id", "label", "nickname", "data_dir", "db_ok", "key_ok", "last_seen", "active", "pending")}
                         for row in rows["items"]]
        return web.json_response(rows)

    async def bind(request):
        cfg, raw = config_io.load(path)
        if request[PAYLOAD].get("revision") != config_io.revision(raw):
            raise config_io.Conflict("配置已有更新，请刷新后再绑定。")
        rows = await asyncio.wait_for(asyncio.to_thread(dashboard_data.accounts, cfg, key_reader, for_binding=True), 8)
        row = next((r for r in rows["items"] if r["id"] == request[PAYLOAD].get("id")), None)
        if not row or not row["key_ok"]:
            raise config_io.Conflict("账号或密钥尚未就绪")
        saved = config_io.save(bridge, path, {"action": "bind", "revision": request[PAYLOAD]["revision"]}, row)
        return receipt(saved, restart=["account"] if saved["restart_required"] else [])

    async def settings(request):
        cfg, raw = config_io.load(path)
        view = config_io.public_config(cfg, raw, bridge)
        mode = {key: "restart" if field in config_io.COLD else "hot" for key, field in settings_keys.items()}
        if request.method == "GET":
            values = {key: view[field] for key, field in settings_keys.items() if key != "token"}
            values["send_interval_ms"] = round(values["send_interval_ms"] * 1000)
            values["token_set"] = view["has_token"]
            return web.json_response({"values": values, "private_url": view["private_url"], "apply": mode, "revision": view["revision"],
                                      "pending_restart": view["restart_required"]})
        changes = request[PAYLOAD].get("changes")
        if not isinstance(changes, dict) or changes.keys() - settings_keys.keys():
            raise ValueError("设置字段无效")
        fields = {settings_keys[key]: val for key, val in changes.items()}
        if "send_interval_ms" in changes:
            value = changes["send_interval_ms"]
            if type(value) is not int or not 0 <= value <= 86400000:
                raise ValueError("发送间隔无效")
            fields["min_send_interval_sec"] = value / 1000
        saved = config_io.save(bridge, path, {"action": "settings", "fields": fields,
                                              "revision": request[PAYLOAD].get("revision")})
        updated, _ = config_io.load(path)
        changed = [k for k in changes if cfg.get(settings_keys[k]) != updated.get(settings_keys[k])]
        live = bridge.ids is not None and cfg["bot_wxid"] == bridge.c["bot_wxid"]
        applied = [k for k in changed if live and mode[k] == "hot"]
        return receipt(saved, applied, [k for k in changed if k not in applied and
                                       updated.get(settings_keys[k]) != bridge.c.get(settings_keys[k])])

    async def whitelist(request):
        cfg, raw = config_io.load(path)
        if request.method == "POST":
            action = request.path[len("/api/"):]
            saved = config_io.save(bridge, path, {**request[PAYLOAD], "action": action})
            peer = request[PAYLOAD]["id"]
            access = config_io.authorization(saved, saved["dynamic"], peer)
            live = config_io.authorization(bridge.c, saved["dynamic"], peer)
            applied, restart = [], []
            if action != "whitelist/map":
                (applied if access["status"] == live["status"] and saved["bot_wxid"] == bridge.c["bot_wxid"]
                 else restart).append("whitelist")
            if action == "whitelist/map" or request[PAYLOAD].get("onebot_id"):
                if saved["restart_required"]:
                    restart.append("mapping")
            return receipt(saved, applied, restart, **access)
        names = getattr(bridge.reader, "names", {}) if cfg["bot_wxid"] == bridge.c["bot_wxid"] else {}
        dynamic = config_io.public_config(cfg, raw, bridge)["dynamic"]
        def entry(peer, number, kind):
            return {**config_io.authorization(cfg, dynamic, peer), "id": peer, "name": names.get(peer) or cfg.get("console_names", {}).get(peer) or peer,
                    "type": kind, "onebot_id": str(number) if number else "",
                    "window": last_windows.get((cfg["bot_wxid"], peer)), "window_checked_at": checked_at}
        defaults = cfg.get("console_owner_defaults", {})
        owners = [entry(peer, None if defaults.get(peer) == n else n, "private")
                  for peer, n in cfg["owner_wxids"].items()]
        rows = [entry(peer, cfg.get("group_ids", {}).get(peer), "group") for peer in cfg["allowed_groups"]]
        private = dict.fromkeys([*config_io.approved_contacts(cfg, bridge), *cfg.get("allowed_private_wxids", [])])
        rows.extend(entry(peer, cfg.get("private_ids", {}).get(peer), "private") for peer in private
                    if peer not in cfg["owner_wxids"])
        return web.json_response({"revision": config_io.revision(raw), "owner": owners[0] if owners else None, "items": owners[1:] + rows,
                                  "checked_at": checked_at})

    async def contacts(request):
        page = int(request.query.get("page", "1"))
        if page < 1:
            raise ValueError("无效页码")
        cfg, _ = config_io.load(path)
        active, pending = account_paths(cfg)
        if (bridge.reader is None or bridge.ids is None or cfg["bot_wxid"] != bridge.c["bot_wxid"]
                or active != pending):
            return web.json_response({"items": [], "total": 0, "available": False})
        kind = request.query.get("type", "all")
        limit = int(request.query.get("limit", 30))
        if kind not in ("all", "group", "private") or not 1 <= limit <= 200:
            raise ValueError("查询范围无效")
        result = dashboard_data.contacts(bridge, request.query.get("q", ""), page, kind, limit)
        dynamic = dict(bridge.ids.db.execute("SELECT wxid,status FROM private_acl"))
        for item in result["items"]:
            item.update(config_io.authorization(cfg, dynamic, item["id"]))
        return web.json_response(result)

    async def logs(request):
        level = request.query.get("level", "")
        if level not in ("", "INFO", "WARN", "ERROR"):
            raise ValueError("无效日志级别")
        after = int(request.query.get("after", 0))
        return web.json_response(state.logs.page(after, level))

    async def windows(request):
        nonlocal checked_at
        state.watch_until = time.monotonic() + 5
        bridge.health.changed.set()
        if bridge.reader is None:
            return web.json_response({"ok": True, "fresh": False, "items": []})
        account = bridge.c["bot_wxid"]
        cfg = dict(bridge.c, allowed_private_wxids=config_io.approved_contacts(bridge.c, bridge))
        rows = await asyncio.wait_for(asyncio.to_thread(dashboard_data.windows, cfg, bridge.reader), 4)
        checked_at = int(time.time())
        last_windows.clear()
        last_windows.update({(account, r["id"]): r["state"] for r in rows["items"]})
        return web.json_response({**rows, "ok": True})

    def current_status():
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
        view["setup"] = hasattr(bridge, "ids") and bridge.ids is None
        if hasattr(bridge, "business_status"):
            business = bridge.business_status()
            for k in ("db_ok", "missing_key_count", "receive_interrupted"):
                view[k] = business[k]
        reader = getattr(bridge, "reader", None)
        points = getattr(reader, "points", {})
        view.update(cursors=len(points), cursor_latest=max((value[0] for value in points.values()), default=None))
        cfg = getattr(bridge, "c", {})
        acct = cfg.get("bot_wxid", "")
        view["readiness"] = {}
        for key, value in (("weixin", view["wechat_alive"]), ("sqlite", checks.get("database")),
                           ("ffmpeg", checks.get("ffmpeg")), ("window", checks.get("window"))):
            if isinstance(value, dict):
                if time.time() - value["checked_at"] > 60:
                    value = None
                else:
                    view["readiness"][key] = value
                    continue
            view["readiness"][key] = {"state": "unknown" if value is None else "ok" if value else "error", "detail": ""}
        if view.get("receive_interrupted") or view.get("missing_key_count"):
            view["readiness"]["sqlite"] = {"state": "error", "detail": "收信中断，请核对分片及密钥。"}
        elif view.get("db_ok") is False:
            view["readiness"]["sqlite"] = {"state": "error", "detail": "数据库未就绪，请检查账号目录和密钥。"}
        elif view["stale"]:
            view["readiness"]["sqlite"] = {"state": "unknown", "detail": "状态已过期，请重新体检。"}
        view["readiness"]["virtual_mic"] = virtual_mic_readiness(
            snapshot.get("virtual_mic"), snapshot.get("wx_voice_gate_reason") if age <= SNAPSHOT_TTL else None)
        view["account"] = {"masked": "••••" + acct[-4:] if acct else ""}
        view["stats"] = {"today_" + k: v if state.counter_date == time.localtime()[:3] else 0
                         for k, v in state.counts.items()}
        queue = getattr(bridge, "send_queue", None)
        system = getattr(bridge, "system_queue", None)
        try:
            memory = win32process.GetProcessMemoryInfo(win32api.GetCurrentProcess())["WorkingSetSize"]
        except OSError:
            memory = None
        view.update(cache=cache_stats(), uptime_sec=int(now-state.started), memory_bytes=memory,
                    queue_depth=sum(q.qsize() for q in (queue, system) if q is not None) + getattr(bridge, "delivering", 0),
                    backoff_sec=max(0, math.ceil(getattr(bridge, "backoff_until", 0) - now)),
                    sender_timeouts=getattr(reader, "sender_timeouts", 0),
                    last_reason=dashboard_data.DISCONNECT.get(getattr(bridge, "last_reason", None)))
        if hasattr(bridge, "ids"):
            disk, _ = config_io.load(path)
            view["pending_restart"] = config_io.pending_restart(disk, bridge)
        return view

    async def status(request):
        return web.json_response(current_status())

    async def diagnostics(request):
        view = current_status()
        counts = [sum(row["state"] == k for row in view["windows"]) for k in ("open", "minimized", "missing", "unknown")]
        cache = view["cache"]
        codes = [e.get("code") or str(e["result"]) for e in view["events"]
                 if e["result"] or e.get("code") in ("wx_media_unconfirmed", "wx_media_failed")]
        codes += [r["code"] for r in checks.values() if isinstance(r, dict) and r.get("state") in ("error", "warn", "unknown") and "code" in r]
        def number(value):
            return str(value) if type(value) is int and value >= 0 else "未知"

        def yes(value):
            return "是" if value is True else "否" if value is False else "未知"

        reasons = dashboard_data.REASONS
        def gate(code):
            return "空闲检测异常" if code.endswith("_check_error") else reasons.get(code, "未知")

        failures = [reasons.get(code, "未知") for code in codes if isinstance(code, str)]
        lines = ["WeChatBridge 1.7.0 · OneBot v11",
                 f"微信在线 {yes(view['wechat_alive'])} · 业务连接 {yes(view['ws_connected'])} · 状态过期 {yes(view['stale'])}",
                 f"收信中断 {yes(view['receive_interrupted'])} · 缺密钥 {number(view['missing_key_count'])} · 映射超时 {number(view['sender_timeouts'])}",
                 "窗口 可见/最小化/缺失/未知 " + "/".join(map(str, counts)),
                 f"快照缓存 命中 {number(cache['hits'])} · 未命中 {number(cache['misses'])} · 字节 {number(cache['bytes'])} · 淘汰 {number(cache['evictions'])}",
                 f"队列 {number(view['queue_depth'])} · 退避 {number(view['backoff_sec'])} 秒 · 断线 {view['last_reason'] or '无记录'}",
                 f"媒体 {gate(view['media_gate_reason'])} · 语音 {gate(view['wx_voice_gate_reason'])}",
                 "最近异常 " + ("、".join(failures[-8:]) or "无记录")]
        return web.Response(text="\n".join(lines), content_type="text/plain")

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
        if inspect.iscoroutinefunction(bridge.dashboard_selfcheck):
            result = await asyncio.wait_for(bridge.dashboard_selfcheck(), 8)
        else:
            result = await asyncio.wait_for(asyncio.to_thread(bridge.dashboard_selfcheck), 5)
        checks.clear()
        checks.update(result)
        return web.json_response(result)

    app = web.Application(middlewares=[protect], client_max_size=16384)
    async def collect_logs(app):
        if not state.logs.rows:
            try:
                tail = await asyncio.wait_for(asyncio.to_thread(dashboard_data.logs, runtime.LOGS / "bridge.log", ""), 1)
                for row in tail:
                    state.logs.seq += 1
                    state.logs.rows.append(dict(row, seq=state.logs.seq))
            except (OSError, TimeoutError):
                logging.warning("历史日志暂不可读")
        logger = logging.getLogger()
        logger.addHandler(state.logs)
        try:
            yield
        finally:
            logger.removeHandler(state.logs)
    app.cleanup_ctx.append(collect_logs)
    app.on_response_prepare.append(secure_headers)
    app.add_routes([web.get("/", index), web.get("/api/health", health),
                    web.post("/api/login", login), web.post("/api/logout", logout),
                    web.post("/api/accounts/scan", accounts), web.post("/api/accounts/bind", bind),
                    web.get("/api/settings", settings), web.post("/api/settings", settings),
                    web.get("/api/whitelist", whitelist), web.post("/api/whitelist/add", whitelist),
                    web.post("/api/whitelist/remove", whitelist), web.post("/api/whitelist/map", whitelist),
                    web.post("/api/windows/refresh", windows), web.get("/api/config", configuration),
                    web.get("/api/accounts", accounts),
                    web.get("/api/contacts", contacts), web.get("/api/logs", logs), web.get("/api/diagnostics", diagnostics), web.get("/api/status", status, allow_head=False),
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
