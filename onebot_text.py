import re
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

MAX_PART_LENGTH = 1400
_BREAKS = (
    re.compile(r"\n[^\S\n]*\n|\n(?=[^\S\n]*(?:#{1,6}\s|[-*+]\s|\d+[.)、]\s*))"),
    re.compile(r"\n"),
    re.compile(r"[。！？!?；;]|[.]\s|[^\S\n]+"),
)


_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_DIVIDER = re.compile(r":?-{3,}:?$")
_HEADING = re.compile(r"^ {0,3}#{1,6}[^\S\r\n]+")
_RULE = re.compile(r"^ {0,3}(?P<marker>[-*_])(?:[ \t]*(?P=marker)){2,}[ \t]*$")


_HTTP = r"https?://"
_LINK_CHAR = r"""[^\s<>"'\x60()[\]（）【】「」《》，。！？、；＠]"""
_IPV6 = r"\[[0-9a-f:.]+\]"
# Parentheses are legal in userinfo. A password separator distinguishes this
# case from a link followed by a closing parenthesis and a text mention.
_USERINFO = r"""(?:[^\s:/?#@<>"'\x60()[\]（）【】「」《》，。！？、；＠]+:[^\s/?#@<>"'\x60[\]（）【】「」《》，。！？、；＠]*@)?"""
_DESTINATION = rf"{_USERINFO}(?:{_LINK_CHAR}|\({_LINK_CHAR}*\)|{_IPV6})+"
_URL_CHAR = r"""[^\s<>"'\x60（）【】「」《》，。！？、；]"""
_URL = re.compile(rf"(?:{_HTTP}|www\.){_URL_CHAR}+", re.I)
_HTTP_OR_AT = re.compile(rf"(?:{_HTTP}|www\.){_DESTINATION}|(?<=[a-z0-9._%+-])@(?=[a-z0-9-]+(?:\.[a-z0-9-]+)+)|(?P<mention>@)", re.I)
_MARKDOWN_LINK = re.compile(
    rf"\[((?:[^\[\]\r\n]|{_IPV6})*)\]\(({_HTTP}{_DESTINATION})\)",
    re.I,
)
_SPACE = re.compile(r"\s*")
_TICKS = re.compile(r"\x60+")
_BOLD = re.compile(r"(?<![\\*])\*\*([^*\r\n]+?)\*\*(?!\*)")
_PROTECTED_URL = re.compile(rf"({_URL.pattern})", _URL.flags)


def _inbound_query(parsed):
    """Keep only media locators understood by the installed article and preview readers."""
    host = parsed.hostname
    article_http = parsed.scheme == "http" and host == "mp.weixin.qq.com"
    port = ":80" if article_http else ":443"
    if (not (article_http or parsed.scheme == "https") or not host or parsed.netloc.lower() not in {host, host + port}
            or len(parsed.query) > 8192):
        return ""
    if host == "mp.weixin.qq.com" and parsed.path in {"/s", "/s/"}:
        formats = {"__biz": r"[A-Za-z0-9_+/=-]{1,256}", "mid": r"[0-9]{1,24}",
                   "idx": r"[0-9]{1,6}", "sn": r"[A-Za-z0-9_-]{1,128}"}
    elif host == "channels.weixin.qq.com" and parsed.path in {"/finder-preview/pages/feed", "/finder-preview/pages/feed/"}:
        formats = dict.fromkeys(("eid", "exportId", "token"), r"[A-Za-z0-9._~!$'()*+,:@/=-]{1,2048}")
    else:
        return ""
    try:
        pairs = parse_qsl(parsed.query.replace("&amp;", "&"), keep_blank_values=True, max_num_fields=48)
    except ValueError:
        return ""
    kept = {}
    for key, value in pairs:
        if key in formats:
            if key in kept or not re.fullmatch(formats[key], value):
                return ""
            kept[key] = value
    if host == "mp.weixin.qq.com":
        checksums = [value for key, value in pairs if key == "chksm"]
        if len(checksums) == 1 and re.fullmatch(r"[0-9a-fA-F]{16,128}", checksums[0]):
            kept["chksm"] = checksums[0]
    if host == "channels.weixin.qq.com" and ("token" not in kept or len(kept) != 2):
        return ""
    return urlencode(kept).replace(".", "%2E")


def _without_wechat_tickets(fields):
    parts = re.split(r"(&amp;|[&;])", fields, flags=re.I)
    kept = []
    for index in range(0, len(parts), 2):
        key, sep, _ = parts[index].partition("=")
        if sep and unquote_plus(key).strip().lower() in {"pass_ticket", "exportkey"}:
            continue
        if kept:
            kept.append(parts[index - 1])
        kept.append(parts[index])
    return "".join(kept)


def redact_links(text, *, inbound=False):
    def redact(match):
        original = match[0]
        trailing = len(original) - len(original.rstrip(")"))
        extra = min(trailing, max(0, original.count(")") - original.count("(")))
        suffix = ")" * extra
        if suffix:
            original = original[:-extra]
        prefix = "" if original.lower().startswith(("http://", "https://")) else "//"
        try:
            parsed = urlsplit(prefix + original)
            host = (parsed.hostname or "").lower()
            private = any(host == name or host.endswith("." + name) for name in (
                "weixin.qq.com", "weixinbridge.com", "qpic.cn", "weixin.qq.com.cn",
                "wechat.com", "wx.qq.com", "tc.qq.com", "wxapp.tc.qq.com",
            ))
            if private:
                # A numeric share scene can be immediately followed by prose.
                if host == "mp.weixin.qq.com" and not parsed.fragment:
                    tail = re.search(r"(?:^|&)scene=[0-9]+([一-鿿]+)$", parsed.query)
                    if tail:
                        suffix = tail[1] + suffix
                query = _inbound_query(parsed) if inbound or host == "mp.weixin.qq.com" else ""
                fragment = ""
            else:
                query = _without_wechat_tickets(parsed.query)
                fragment = _without_wechat_tickets(parsed.fragment)
            if not (private or query != parsed.query or fragment != parsed.fragment or "@" in parsed.netloc):
                return match[0]
            safe = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1],
                                   query=query, fragment=fragment)
            return urlunsplit(safe).removeprefix(prefix) + suffix
        except ValueError:
            return "[链接]" + suffix
    return _URL.sub(redact, text)


def _expand_inline_links(text):
    def expand(start, stop):
        previous_end = -1

        def replace(match):
            nonlocal previous_end
            title, url = match.groups()
            title = title.strip()
            label = f"{title} " if title and title != url else ""
            at = start + match.start()
            end = start + match.end()
            leading = " " if at and at != previous_end and not text[at - 1].isspace() else ""
            trailing = " " if end < len(text) and not text[end].isspace() else ""
            previous_end = end
            return f"{leading}{label}{url}{trailing}"

        parts = _PROTECTED_URL.split(_MARKDOWN_LINK.sub(replace, text[start:stop]))
        parts[::2] = [_BOLD.sub(r"\1", part) for part in parts[::2]]
        return _HTTP_OR_AT.sub(lambda m: "＠" if m.lastgroup == "mention" else m[0], "".join(parts))

    # Pair equal-length backtick runs without rescanning unmatched delimiters.
    ticks = list(_TICKS.finditer(text))
    following = {}
    closers = {}
    for index in range(len(ticks) - 1, -1, -1):
        width = len(ticks[index][0])
        if width in following:
            closers[index] = following[width]
        following[width] = index

    output = []
    index = start = 0
    while index < len(ticks):
        if index not in closers:
            index += 1
            continue
        end = ticks[closers[index]].end()
        output.append(expand(start, ticks[index].start()))
        output.append(text[ticks[index].start():end])
        start = end
        index = closers[index] + 1
    output.append(expand(start, len(text)))
    return "".join(output)


def sanitize_outbound(text):
    """Keep HTTP links clickable, redact credentials, and neutralize text mentions."""
    output = []
    prose = []
    fence = None
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line.rstrip("\r\n"))
        if fence:
            output.append(line)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
        elif marker:
            output.append(_expand_inline_links("".join(prose)))
            prose.clear()
            fence = marker[1]
            output.append(line)
        elif not _RULE.fullmatch(line.rstrip("\r\n")):
            prose.append(_HEADING.sub("", line))
    output.append(_expand_inline_links("".join(prose)))
    return redact_links("".join(output))


def _cells(line):
    if not line.strip() or line.startswith(("    ", "\t")):
        return []
    cells = re.split(r"(?<!\\)\|", line.strip())
    if len(cells) < 2:
        return []
    if not cells[0].strip():
        cells.pop(0)
    if cells and not cells[-1].strip():
        cells.pop()
    return [cell.strip().replace(r"\|", "|") for cell in cells]


def _table_row(line, width, outer_pipes):
    body = line.strip()
    if (_FENCE.match(line.rstrip("\r\n"))
            or body.startswith("[") and body.endswith("]")
            or outer_pipes and not (body.startswith("|") and body.endswith("|"))):
        return []
    cells = _cells(line)
    return cells if len(cells) == width else []


def format_wechat_tables(text):
    lines = text.splitlines(keepends=True)
    output = []
    fence = None
    pos = 0
    while pos < len(lines):
        line = lines[pos]
        marker = _FENCE.match(line.rstrip("\r\n"))
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        elif pos + 2 < len(lines):
            header = _cells(line)
            dividers = _cells(lines[pos + 1])
            outer_pipes = line.strip().startswith("|") and line.strip().endswith("|")
            if (len(header) >= 2 and len(dividers) == len(header)
                    and all(_DIVIDER.fullmatch(cell) for cell in dividers)
                    and _table_row(lines[pos + 2], len(header), outer_pipes)):
                pos += 2
                while pos < len(lines) and (row := _table_row(lines[pos], len(header), outer_pipes)):
                    fields = " ".join(f"{name} {value}".strip() for name, value in zip(header[1:], row[1:]) if value)
                    ending = lines[pos][len(lines[pos].rstrip("\r\n")):]
                    entries = "：".join(part for part in (row[0], fields) if part)
                    if entries:
                        output.append(f"• {entries}" + ending)
                    pos += 1
                continue
        output.append(line)
        pos += 1
    return "".join(output)


def split_wechat_text(text: str, *, limit: int = MAX_PART_LENGTH) -> list[str]:
    """Split eligible long text at natural boundaries where possible."""
    text = text.strip().replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\s{100,}", lambda match: "\n\n" if "\n" in match[0] else " ", text)
    if len(text) <= limit and (len(text) <= 200 or (len(text) <= 450 and "\n" not in text)):
        return [text] if text else []

    slots = max(4, (len(text) + limit - 1) // limit)
    urls = iter(_URL.finditer(text))
    url = next(urls, None)
    start, end = 0, len(text)
    parts = []
    while start < end:
        remaining = end - start
        if parts and remaining <= limit and (slots <= 1 or remaining <= 400):
            break
        first = _SPACE.match(text, start).end()
        low = max(start + min(220, remaining // 3, limit), end - max(1, slots - 1) * limit)
        high = min(start + limit, end - 1, max(start + 450, low))
        low = min(low, high)
        target = min(high, max(low, start + min(360, remaining // 2)))
        cut = target
        for breaks in _BREAKS:
            candidates = (m.end() for m in breaks.finditer(text, max(start, low - 2), high + 1)
                          if low <= m.end() <= high and first < m.end())
            if (boundary := min(candidates, key=lambda pos: abs(pos - target), default=None)) is not None:
                cut = boundary
                break
        while url and url.end() <= cut:
            url = next(urls, None)
        if url and url.start() < cut:
            # An oversized URL at the start goes out whole.
            cut = url.end() if url.end() <= start + limit or url.start() <= first else url.start()
        if cut <= start:
            break
        parts.append(text[start:cut])
        start = cut
        slots -= 1
    if start < end:
        parts.append(text[start:])
    return parts
