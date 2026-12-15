"""Console configuration edits. Calls run serially on the bridge event loop."""
import hashlib
import json
import math
import re
import secrets
from urllib.parse import urlsplit

from dashboard_auth import private_write

DEFAULTS = {"allowed_private_wxids": [], "allowed_groups": [], "owner_wxids": {}, "group_ids": {},
            "media_idle_sec": 120, "min_send_interval_sec": 3,
            "quiet_text_fullscreen": False, "pause_on_lock": False, "quiet_text_input": False}
HOT = ("allowed_private_wxids", "allowed_groups", "min_send_interval_sec", "media_idle_sec",
       "quiet_text_input", "quiet_text_fullscreen", "pause_on_lock")
COLD = ("bot_wxid", "account_folder", "bot_self_id", "owner_wxids", "group_ids", "private_ids", "ws_url", "ws_token",
        "xwechat_files_dir", "dependency_dirs", "state_dir", "media_python", "dashboard")
COOKIE_MASK = "••••••••"


class Conflict(ValueError):
    pass


def initial(root):
    cfg = json.loads((root / "config.example.json").read_bytes())
    cfg.update(bot_wxid="", allowed_groups=[], owner_wxids={}, ws_token="",
               dashboard={"enabled": True, "port": 23200})
    return cfg


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def load(path):
    raw = _read(path)
    return (json.loads(raw) if raw else initial(path.parent)), raw


def revision(raw):
    return hashlib.sha256(raw).hexdigest()


def number(value):
    if type(value) is int or isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        if 0 < int(value) < 2**63 - 1:
            return int(value)
    raise ValueError("OneBot 编号须为有效正整数")


def peer_id(peer, group):
    if (not isinstance(peer, str) or not re.fullmatch(r"[\w.-]{1,128}(?:@chatroom)?", peer, re.ASCII)
            or peer.endswith("@chatroom") != group):
        raise ValueError("请核对联系人或群 ID")
    return peer


def validate(cfg):
    if not cfg.get("bot_wxid"):
        raise ValueError("请先登录微信并绑定账号")
    peer_id(cfg["bot_wxid"], False)
    for key, group in (("allowed_groups", True), ("allowed_private_wxids", False)):
        items = cfg.get(key, [])
        if not isinstance(items, list) or any(peer_id(p, group) == cfg["bot_wxid"] for p in items):
            raise ValueError("白名单格式有误")
    nums = {number(cfg["bot_self_id"])}
    for key, group in (("owner_wxids", False), ("group_ids", True), ("private_ids", False)):
        if not isinstance(cfg.get(key, {}), dict):
            raise ValueError("身份映射格式有误")
        for peer, n in cfg.get(key, {}).items():
            if peer_id(peer, group) == cfg["bot_wxid"] or number(n) in nums or type(n) is not int:
                raise ValueError("主人或群映射冲突")
            nums.add(n)
    for key in ("min_send_interval_sec", "media_idle_sec"):
        val = cfg.get(key, DEFAULTS[key])
        if type(val) not in (int, float) or not math.isfinite(val) or not 0 <= val <= 86400:
            raise ValueError("时间须为 0 至 86400 秒之间的数值")
    for key in ("quiet_text_input", "quiet_text_fullscreen", "pause_on_lock"):
        if type(cfg.get(key, False)) is not bool:
            raise ValueError("防打扰开关格式有误")
    url = cfg.get("ws_url")
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("WebSocket 地址无效")
    parts = urlsplit(url)
    if (parts.scheme not in ("ws", "wss") or not parts.hostname or parts.username is not None
            or parts.fragment or parts.port == 0):
        raise ValueError("请填写有效的 ws 或 wss 地址")


def approved_contacts(cfg, bridge):
    peers = dict.fromkeys(cfg.get("allowed_private_wxids", ()))
    if bridge.ids is not None and cfg["bot_wxid"] == bridge.c["bot_wxid"]:
        for peer, status in bridge.ids.db.execute("SELECT wxid,status FROM private_acl ORDER BY short_id"):
            if status == "approved":
                peers[peer] = None
            elif status == "ignored":
                peers.pop(peer, None)
    return [peer for peer in peers if peer not in cfg["owner_wxids"]]


def public_config(cfg, raw, bridge):
    view = {k: cfg.get(k, default) for k, default in DEFAULTS.items()}
    for k in ("owner_wxids", "group_ids"):
        view[k] = {peer: str(num) for peer, num in view[k].items()}
    for k in ("ws_url", "bot_wxid"):
        view[k] = cfg.get(k, "")
    endpoint = urlsplit(view["ws_url"])
    secret = cfg.get("ws_token")
    view["private_url"] = bool(endpoint.username is not None or endpoint.query or endpoint.fragment
                               or secret and secret in view["ws_url"])
    if view["private_url"]:
        view["ws_url"] = ""
    same = cfg.get("bot_wxid") == bridge.c.get("bot_wxid")
    mapped = {}
    dynamic = {}
    if same and bridge.ids is not None:
        mapped = {peer: str(n) for peer,n in bridge.ids.db.execute("SELECT wxid,num FROM ids WHERE kind='group'")
                  if peer in cfg.get("allowed_groups", [])}
        dynamic = dict(bridge.ids.db.execute("SELECT wxid,status FROM private_acl"))
    view.update(revision=revision(raw), bot_self_id=str(cfg["bot_self_id"]), has_token=bool(cfg.get("ws_token")),
                restart_required=(bridge.ids is None and bool(cfg["bot_wxid"]) or any(
                    cfg.get(k, DEFAULTS.get(k)) != bridge.c.get(k, DEFAULTS.get(k)) for k in COLD)),
                active_account=bridge.c.get("bot_wxid", ""), mapped=mapped, dynamic=dynamic)
    return view


def verify_ids(bridge, cfg):
    if bridge.ids is None or cfg["bot_wxid"] != bridge.c.get("bot_wxid"):
        return
    bridge.ids.configure_groups(cfg.get("group_ids", {}), check_only=True)
    for peer, n in {**cfg.get("private_ids", {}), cfg["bot_wxid"]: cfg["bot_self_id"], **cfg["owner_wxids"]}.items():
        row = bridge.ids.db.execute("SELECT kind,wxid FROM ids WHERE num=?", (n,)).fetchone()
        if row and row != ("user", peer):
            raise ValueError("OneBot 编号与现有映射冲突")


def apply_live(bridge, cfg):
    if cfg["bot_wxid"] != bridge.c.get("bot_wxid") or bridge.ids is None:
        return
    updated = dict(bridge.c)
    for key in HOT:
        updated[key] = cfg.get(key, DEFAULTS[key])
    # A group with a new fixed number becomes available under that number after restart.
    mapping = cfg.get("group_ids", {})
    updated["allowed_groups"] = [p for p in updated["allowed_groups"] if p in bridge.c["allowed_groups"] or p not in mapping or
        bridge.ids.db.execute("SELECT num FROM ids WHERE kind='group' AND wxid=?", (p,)).fetchone() == (mapping[p],)]
    bridge.ids.reserved = set(bridge.ids.fixed) | set(cfg.get("private_ids", {}).values()) | {cfg["bot_self_id"], *cfg["owner_wxids"].values(), *mapping.values()}
    before = set(bridge.c.get("allowed_private_wxids", [])) | set(bridge.c["allowed_groups"])
    after = set(updated["allowed_private_wxids"]) | set(updated["allowed_groups"])
    for peer in before - after:
        bridge.private_generation[peer] = bridge.private_generation.get(peer, 0) + 1
        kind = "group" if peer.endswith("@chatroom") else "private"
        # A normal inbound window already has a number. Avoid allocating one after disk commit.
        for window in tuple(bridge.inbound):
            if window[0] == kind and bridge.peer(*window) == peer:
                bridge.inbound.pop(window, None)
    bridge.c = updated
    bridge.sender.interval = updated["min_send_interval_sec"]
    bridge.sender.media_idle_sec = updated["media_idle_sec"]
    bridge.health.changed.set()


def save(bridge, path, body, candidate=None):
    cfg, raw = load(path)
    if body.get("revision") != revision(raw):
        raise Conflict("配置已有更新，请刷新后再保存")
    action = body.get("action")
    if action == "bind" and candidate:
        if candidate["account"] != cfg.get("bot_wxid"):
            if cfg.get("bot_wxid"):
                cfg.setdefault("legacy_state_account", cfg["bot_wxid"])
            cfg.update(private_ids={}, console_names={}, console_owner_defaults={}, owner_wxids={}, allowed_groups=[], allowed_private_wxids=[], group_ids={})
        cfg.update(account_folder=candidate["folder"], bot_wxid=candidate["account"])
        if "parent" in candidate:
            cfg["xwechat_files_dir"] = candidate["parent"]
        if not cfg.get("ws_token"):
            cfg["ws_token"] = secrets.token_urlsafe(32)
    elif action == "settings":
        fields = body.get("fields")
        if not isinstance(fields, dict) or fields.keys() - {
                "ws_url", "ws_token", "bot_self_id", *HOT[2:]}:
            raise ValueError("设置字段无效")
        fields = dict(fields)
        if fields.get("ws_url") == "":
            fields.pop("ws_url")
        if fields.get("ws_token") in (None, "", COOKIE_MASK):
            fields.pop("ws_token", None)
        elif not isinstance(fields["ws_token"], str) or not fields["ws_token"].strip() or any(
                ord(c) < 32 or ord(c) == 127 for c in fields["ws_token"]):
            raise ValueError("连接令牌格式无效")
        if "bot_self_id" in fields:
            fields["bot_self_id"] = number(fields["bot_self_id"])
        cfg.update(fields)
    elif action in ("whitelist/add", "whitelist/remove", "whitelist/map"):
        peer = body.get("id")
        group = isinstance(peer, str) and peer.endswith("@chatroom")
        peer_id(peer, group)
        owners = cfg["owner_wxids"]
        items = cfg.setdefault("allowed_groups" if group else "allowed_private_wxids", [])
        mapping = cfg.setdefault("group_ids" if group else "private_ids", {})
        names = cfg.setdefault("console_names", {})
        if action == "whitelist/add":
            if peer in owners or peer in items:
                raise Conflict("会话已授权")
            if body.get("type") != ("group" if group else "private"):
                raise ValueError("会话类型错误")
            name = body.get("name", "")
            if not isinstance(name, str) or len(name) > 256:
                raise ValueError("名称无效")
            names[peer] = name
            items.append(peer)
        elif peer not in owners and peer not in items:
            raise Conflict("会话不存在")
        if action == "whitelist/remove":
            if peer in owners:
                raise Conflict("主人不能移除")
            items.remove(peer)
            names.pop(peer, None)
            mapping.pop(peer, None)
        elif peer in owners:
            if "onebot_id" not in body:
                raise ValueError("缺少映射")
            defaults = cfg.setdefault("console_owner_defaults", {})
            baseline = defaults.setdefault(peer, owners[peer])
            owners[peer] = baseline if body["onebot_id"] == "" else number(body["onebot_id"])
        elif body.get("onebot_id") not in (None, ""):
            mapping[peer] = number(body["onebot_id"])
        else:
            mapping.pop(peer, None)
    elif action in ("owner", "group", "private"):
        peer = peer_id(body.get("peer"), action == "group")
        adding = body.get("enable")
        if type(adding) is not bool:
            raise ValueError("缺少操作类型")
        if action == "owner":
            cfg.get("console_owner_defaults", {}).pop(peer, None)
            owners = cfg.setdefault("owner_wxids", {})
            if adding:
                owners[peer] = number(body.get("number"))
            else:
                owners.pop(peer, None)
        else:
            items = cfg.setdefault("allowed_groups" if action == "group" else "allowed_private_wxids", [])
            if adding and peer not in items:
                items.append(peer)
            if not adding and peer in items:
                items.remove(peer)
            if action == "group" and not adding:
                cfg.get("group_ids", {}).pop(peer, None)
            if action == "group" and adding and body.get("number"):
                cfg.setdefault("group_ids", {})[peer] = number(body["number"])
    else:
        raise ValueError("不支持此操作")
    validate(cfg)
    verify_ids(bridge, cfg)
    if not raw or cfg != json.loads(raw):
        if raw:
            private_write(path.with_suffix(".json.bak"), raw)
        if _read(path) != raw:
            raise Conflict("配置已被其他程序更改")
        updated = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode()
        private_write(path, updated, create=not raw)
        raw = updated
    apply_live(bridge, cfg)
    return public_config(cfg, raw, bridge)
