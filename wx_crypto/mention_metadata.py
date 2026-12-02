"""Bounded mention identities from a message row's source XML, never its body."""

import re
import xml.etree.ElementTree as ET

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
        # The verified 4.1.15.13 sample stores this XML in a Zstd frame.
        # Import only when needed; dry startup has no native reader dependency.
        try:
            import zstandard

            if zstandard.get_frame_parameters(value).window_size > MAX_SOURCE_BYTES:
                return None
            size = zstandard.frame_content_size(value)
            if (
                size not in (zstandard.CONTENTSIZE_UNKNOWN, zstandard.CONTENTSIZE_ERROR)
                and size > MAX_SOURCE_BYTES
            ):
                return None
            value = zstandard.ZstdDecompressor().decompress(
                value, max_output_size=MAX_SOURCE_BYTES, allow_extra_data=False
            )
        except Exception:  # noqa: BLE001 - malformed optional metadata must not stop text delivery
            return None
    return value.decode("utf-8", errors="strict")


def parse_source_mentions(value):
    """Return exact identities, or None when trustworthy metadata is unavailable."""
    try:
        text = _decode_source(value)
        if not text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
            return None
        document = ET.fromstring(text)
        if document.tag != "msgsource":
            return None
        fields = document.findall("./atuserlist")
        if len(fields) != 1 or len(list(document.iter("atuserlist"))) != 1:
            return None
        field = fields[0]
        if len(field) or field.attrib:
            return None
        tokens = [token for token in re.split(r"[,\s]+", field.text or "") if token]
        if len(tokens) > MAX_MENTIONS or any(
            token != "notify@all" and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token) for token in tokens
        ):
            return None
        return tuple(dict.fromkeys(tokens))
    except (UnicodeError, ValueError, ET.ParseError):
        return None
