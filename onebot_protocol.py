"""OneBot actions for an authorized event source and an asynchronous delivery sink."""

import logging
import re
from string import punctuation
from unicodedata import category

from onebot_text import format_wechat_tables, sanitize_outbound, split_wechat_text
from onebot_text import redact_links as redact_links

LOG = logging.getLogger(__name__)
FORWARD = {"send_group_forward_msg", "send_private_forward_msg"}
SEND = {"send_group_msg", "send_private_msg", "send_msg"} | FORWARD
QUERY = {"get_group_msg_history", "get_msg", "get_forward_msg", "get_wx_finder"}
CQ = re.compile(r"\[CQ:(\w+)((?:,[^\[\]]*)?)\]")


def decode(value, parameter=False):
    if parameter:
        value = value.replace("&#44;", ",")
    return value.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


def segments(message, auto_escape=False):
    if isinstance(message, dict):
        message = [message]
    if isinstance(message, list):
        if any(not isinstance(x, dict) or not isinstance(x.get("data"), dict)
               or not isinstance(x.get("type"), str) for x in message):
            raise ValueError("invalid message segment")
        return message
    if not isinstance(message, str):
        raise ValueError("invalid message")
    if auto_escape:
        return [{"type": "text", "data": {"text": message}}]
    result = []
    start = 0
    for match in CQ.finditer(message):
        if start < match.start():
            result.append({"type": "text", "data": {"text": decode(message[start:match.start()])}})
        fields = {}
        for item in match[2].split(",")[1:]:
            key, value = item.split("=", 1)
            fields[key] = decode(value, True)
        result.append({"type": match[1], "data": fields})
        start = match.end()
    if start < len(message):
        result.append({"type": "text", "data": {"text": decode(message[start:])}})
    return result


class ImageGateDeferred(Exception):
    """The desktop worker declined the image before sending it."""


def delivery_plan(chain, idle, reason="idle_gate", *, nickname=lambda qq: "群成员"):
    parts = []
    pending = []
    skipped = False
    after_mention = False

    def flush():
        nonlocal after_mention
        text = sanitize_outbound(format_wechat_tables("".join(pending))).strip()
        if text:
            for piece in split_wechat_text(text) or [text]:
                if piece:
                    parts.append({"type": "text", "data": {"text": piece}})
        pending.clear()
        after_mention = False

    visible_face = idle or any(s["type"] in ("text", "at") for s in chain)
    for segment in chain:
        kind, data = segment["type"], segment["data"]
        if kind == "text":
            text = str(data["text"])
            if text:
                if (after_mention and not text[0].isspace() and text[0] not in punctuation
                        and not category(text[0]).startswith("P")):
                    pending.append(" ")
                pending.append(text)
                after_mention = False
            continue
        if kind == "at":
            qq = str(data["qq"])
            name = "全体成员" if qq == "all" else nickname(qq)
            if name:
                if pending and not pending[-1][-1].isspace():
                    pending.append(" ")
                pending.append(f"＠{name}")
                after_mention = True
        elif kind == "face":
            if visible_face:
                pending.append(" [表情] ")
                after_mention = False
            else:
                skipped = True
        elif kind == "reply":
            continue
        elif kind == "image" and not idle:
            skipped = True
        elif kind in ("image", "record", "video"):
            flush()
            parts.append(segment)
        else:
            raise ValueError("unsupported message segment")
    flush()
    if skipped:
        LOG.info("微信安全门禁跳过随附媒体 reason=%s", reason)
    return parts


def send_target(action, params):
    kind = {
        "send_group_msg": "group", "send_group_forward_msg": "group",
        "send_private_msg": "private", "send_private_forward_msg": "private",
    }.get(action)
    kind = kind or params.get("message_type") or ("group" if "group_id" in params else "private")
    if kind not in ("group", "private") or params.get("message_type", kind) != kind:
        raise ValueError("invalid message type")
    return kind, int(params["group_id" if kind == "group" else "user_id"])


def response(echo, code, data=None, message=""):
    return {"status": "failed" if code else "ok", "retcode": code, "message": message,
            "data": data, "echo": echo}
