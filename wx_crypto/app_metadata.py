"""Extract conversation-scoped metadata from parsed WeChat app messages."""

import re
from urllib.parse import urlsplit

from wx_crypto.message_content import Payloads
from wx_document import valid_title


def xml_int(node, field):
    try:
        return int(node.findtext(field) or 0)
    except ValueError:
        return 0


def document_metadata(sender, created, subtype, *payloads, parsed=None):
    parsed = parsed if parsed is not None else Payloads(*payloads, sender=sender)
    for app in parsed.nodes("appmsg"):
        if (xml_int(app, "type") or subtype) != 6:
            continue
        title = (app.findtext("title") or "").strip()
        md5 = (app.findtext("md5") or app.findtext("appattach/filemd5") or "").strip()
        if valid_title(title):
            return dict(type="document", title=title, created=created,
                        size=xml_int(app, "appattach/totallen"),
                        md5=md5 if re.fullmatch(r"[a-fA-F0-9]{32}", md5) else "")
    return None


def finder_text(feed, field, limit):
    text = re.sub(r"(?:https?:)?//[^\s<>]+", "", feed.findtext(field) or "", flags=re.IGNORECASE)
    return " ".join(text.split())[:limit]


def finder_url(value):
    if not value or len(value) > 4096 or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        return ""
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.netloc == url.hostname and not url.fragment
                and url.hostname and url.hostname.endswith((".qq.com", ".qpic.cn"))):
            return value
    except ValueError:
        pass
    return ""


def finder_details(feed):
    media = (feed.findall("mediaList/media") + feed.findall("media"))[:12]
    media_type = xml_int(feed, "mediaType") or next((kind for item in media
                                                    if (kind := xml_int(item, "mediaType"))), 0)
    duration = next((duration for item in [feed, *media] for field in ("videoPlayDuration", "duration")
                     if 0 < (duration := xml_int(item, field)) <= 86400), 0)
    covers = list(dict.fromkeys(url for field in ("coverUrl", "thumbUrl") for item in [feed, *media]
                                if (url := finder_url(item.findtext(field)))))[:4]
    images = []
    if media_type == 2:
        for item in media or [feed]:
            if xml_int(item, "mediaType") in (0, 2):
                url = next((url for field in ("fullUrl", "url", "coverUrl", "thumbUrl")
                            if (url := finder_url(item.findtext(field)))), "")
                if url and url not in images:
                    images.append(url)
    return dict(kind="images" if media_type == 2 else "video", author=finder_text(feed, "nickname", 80),
                description=finder_text(feed, "desc", 200), duration=duration, cover_urls=covers, image_urls=images)


def finder_card(info):
    details = "｜".join(filter(None, (info["author"], info["description"]))) if info else ""
    return f"[视频号：{details}]" if details else "[视频号]"


