"""Bounded mention identities from a message row's source XML, never its body."""

import re
from .message_content import xml_root

MAX_SOURCE_BYTES = 65536
MAX_MENTIONS = 128
MENTION_SOURCE = "wechat.source.atuserlist"


def _decode_source(value):
    if isinstance(value, str):
        return (
            value
            if len(value) <= MAX_SOURCE_BYTES
            and len(value.encode("utf-8")) <= MAX_SOURCE_BYTES
            else None
        )
    if not isinstance(value, bytes) or len(value) > MAX_SOURCE_BYTES:
        return None
    if value.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            import zstandard

            with zstandard.ZstdDecompressor().stream_reader(value) as stream:
                value = stream.read(MAX_SOURCE_BYTES + 1)
            if len(value) > MAX_SOURCE_BYTES:
                return None
        except Exception:  # noqa: BLE001 - malformed optional metadata must not stop text delivery
            return None
    return value.decode("utf-8", errors="strict")


def parse_source_mentions(value):
    """Return exact identities, or None when trustworthy metadata is unavailable."""
    try:
        text = _decode_source(value)
        document = xml_root(text) if text else None
        if document is None or document.tag != "msgsource":
            return None
        fields = document.findall("./atuserlist")
        if len(fields) != 1 or len(list(document.iter("atuserlist"))) != 1:
            return None
        field = fields[0]
        if len(field) or field.attrib:
            return None
        tokens = [token for token in re.split(r"[,\s]+", field.text or "") if token]
        valid = (token for token in tokens if token == "notify@all" or
                 re.fullmatch(r"[A-Za-z0-9_.-]{1,128}(?:@openim)?", token))
        mentions = tuple(dict.fromkeys(valid))[:MAX_MENTIONS]
        return mentions if mentions or not tokens else None
    except (UnicodeError, ValueError):
        return None
