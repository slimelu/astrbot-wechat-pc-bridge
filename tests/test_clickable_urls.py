import unittest

from onebot_protocol import delivery_plan, redact_links
from onebot_text import sanitize_outbound, split_wechat_text


ARTICLE = "https://example.org/article/example.html"


def deliver(text):
    chain = [{"type": "text", "data": {"text": text}}]
    return "".join(part["data"]["text"] for part in delivery_plan(chain, idle=True))


def test_outbound_removes_headings_and_rules_outside_fences():
    text = "  ## **标题**\n---\n正文\n* * *\n~~~text\n# 保留\n---\n~~~\n#### 结尾"
    assert deliver(text) == "标题\n正文\n~~~text\n# 保留\n---\n~~~\n结尾"


def test_outbound_table_omits_empty_cells():
    table = "| 城市 | 温度 | 天气 |\n| --- | --- | --- |\n| 海口 | 26℃ | |\n| 广州 | | 晴 |"
    assert deliver(table) == "• 海口：温度 26℃\n• 广州：天气 晴"


def test_onebot_mention_spaces_following_text_only_when_needed():
    tag = {"type": "at", "data": {"qq": "all"}}
    for suffix, expected in (("，你好", "，你好"), (", hello", ", hello"), ("!hello", "!hello"),
                             ("  请确认", "  请确认"), ("请确认", " 请确认")):
        text = {"type": "text", "data": {"text": suffix}}
        assert delivery_plan([tag, text], True)[0]["data"]["text"] == "＠全体成员" + expected


class ClickableURLTests(unittest.TestCase):
    def test_bold_markers_are_removed_only_from_prose(self):
        prose = "**Gemini Robotics** and **another**"
        protected = "`**code**` https://example.org/**path**\n```text\n**bold**\n```"
        text = f"{prose} {protected}\n**first line\nsecond line**"
        self.assertEqual(sanitize_outbound(text),
                         f"Gemini Robotics and another {protected}\n**first line\nsecond line**")

    def test_cctv_sample(self):
        self.assertEqual(deliver(f"[示例文章]({ARTICLE})请阅读。"),
                         f"示例文章 {ARTICLE} 请阅读。")

    def test_duplicate_empty_and_parentheses(self):
        url = "https://example.org/wiki/Mercury_(planet)"
        self.assertEqual(deliver(f"[{url}]({url})、[]({url})。"), f"{url} 、 {url} 。")

    def test_non_url_mention_and_url_at(self):
        url = "https://example.org/@channel"
        self.assertEqual(deliver(f"@朋友 [频道]({url})!"), f"＠朋友 频道 {url} !")

    def test_markdown_in_code(self):
        tick = chr(96)
        link = "[示例](https://example.org/@channel)"
        text = f"{tick}{link}{tick}\n{tick*3}markdown\n{link}\n{tick*3}"
        self.assertEqual(deliver(text), text)

    def test_redaction(self):
        dirty = "https://fixture-user:fixture-value@example.org/@channel?pass_ticket=fixture"
        clean = "https://example.org/@channel"
        self.assertEqual(redact_links(dirty), clean)
        self.assertEqual(deliver(f"[{dirty}]({dirty})!"), f"{clean} !")
        self.assertEqual(deliver(f"[示例]({dirty})后文"), f"示例 {clean} 后文")

    def test_redaction_covers_malformed_query(self):
        url = "https://example.org/path"
        for value in ("(fixture", "fixture)tail"):
            self.assertEqual(redact_links(f"{url}?pass_ticket={value}"), url)

    def test_adjacent_links_do_not_swallow_credentials(self):
        first = "https://example.org/path_"
        dirty = "https://fixture-user:fixture-value@example.net/path"
        self.assertEqual(deliver(f"{first}[]({dirty})"), f"{first} https://example.net/path")

    def test_onebot_mention_is_outside_url(self):
        chain = [
            {"type": "text", "data": {"text": "https://example.org/path?pass_ticket=fixture"}},
            {"type": "at", "data": {"qq": "all"}},
            {"type": "text", "data": {"text": "后文"}},
        ]
        self.assertEqual(delivery_plan(chain, idle=True)[0]["data"]["text"],
                         "https://example.org/path ＠全体成员 后文")

    def test_closing_parenthesis_and_mention_are_outside_url(self):
        self.assertEqual(deliver("(https://example.org/path)@朋友"),
                         "(https://example.org/path)＠朋友")
        url = "https://example.org/path"
        dirty = "https://fixture-user:fixture)value@example.org/path"
        self.assertEqual(redact_links(dirty), url)

    def test_ipv6_duplicate_title(self):
        url = "http://[2001:db8::1]/p"
        self.assertEqual(deliver(f"[{url}]({url})"), url)

    def test_link_before_inline_code(self):
        url = "https://example.org/path"
        tick = chr(96)
        self.assertEqual(deliver(f"[]({url}){tick}示例{tick}"), f"{url} {tick}示例{tick}")

    def test_split_keeps_url_atomic(self):
        for size in (40, 200):
            url = "https://example.org/" + "a" * size + "?q=1;v=2"
            text = "字" * 75 + url + " " + "字" * 100
            with self.subTest(size=size):
                parts = split_wechat_text(text, limit=80)
                self.assertEqual("".join(parts), text)
                self.assertEqual(sum(url in part for part in parts), 1)


def test_article_checksum_is_optional_and_never_preserves_tracking():
    from urllib.parse import parse_qs, urlsplit

    from onebot_text import redact_links

    base = "https://mp.weixin.qq.com/s?__biz=example&mid=123&idx=1&sn=example"
    expected = parse_qs(urlsplit(base).query)
    for checksum in ("Ab" * 8, "aB" * 64):
        url = redact_links(base + "&chksm=" + checksum + "&sharer_shareinfo=example"
                           "&sharer_shareinfo_first=example&mpshare=1&scene=2&srcid=3", inbound=True)
        assert parse_qs(urlsplit(url).query) == dict(expected, chksm=[checksum])
    for suffix in ("", "&chksm=", "&chksm=ab", "&chksm=" + "g" * 16, "&chksm=" + "a" * 129,
                   "&chksm=" + "a" * 16 + "&chksm=" + "b" * 16):
        url = redact_links(base + suffix, inbound=True)
        assert parse_qs(urlsplit(url).query) == expected
    assert not urlsplit(redact_links(base + "&mid=345&chksm=" + "a" * 16, inbound=True)).query


def test_article_card_source_and_summary():
    from wx_reader import Reader

    reader = Reader.__new__(Reader)
    reader.config = {"trigger_prefix": "", "bot_wxid": "fixture-bot"}
    url = "https://mp.weixin.qq.com/s/example"
    for source, fallback, label in ((" 来源 ", "备用", "来源｜标题"), (" ", " 备用 ", "备用｜标题"),
                                    ("标题", "备用", "标题"), ("", "", "标题")):
        xml = (f"<msg><appmsg><title>标题</title><type>5</type><url>{url}</url>"
               f"<des>{'内容  ' * 120}</des><sourcedisplayname>{source}</sourcedisplayname>"
               f"</appmsg><appinfo><appname>{fallback}</appname></appinfo></msg>")
        text, *_ = reader.trigger("fixture", xml, None, base=49)
        assert text == f"[分享: {label}] {url} " + ("内容 " * 120)[:300].rstrip()

def test_outbound_wechat_article_keeps_public_locators():
    base = "https://mp.weixin.qq.com/s?__biz=example&mid=123&idx=1&sn=example&chksm=" + "ab" * 8
    dirty = base + "&pass_ticket=fixture&uin=fixture&exportkey=fixture#private"
    assert deliver(dirty) == base
    assert redact_links(dirty, inbound=True) == base
    assert deliver("https://other.weixin.qq.com/s?pass_ticket=fixture&sn=example") == "https://other.weixin.qq.com/s"


def test_other_hosts_keep_query_locators_and_encoding():
    url = "https://www.xiaohongshu.com/explore/example?xsec_token=example%3D&my_sig=sample&key=example&sn=xyz"
    assert deliver(url) == url
    assert redact_links(url, inbound=True) == url
    assert redact_links(url + "&%70ass_ticket=fixture&exportkey=fixture") == url
    assert redact_links(url.replace("https://", "https://fixture-user:fixture-value@")) == url


def test_reader_shares_unrecognized_appmsg_only_with_title_and_http_url():
    from wx_reader import Reader

    reader = Reader.__new__(Reader)
    reader.config = {"trigger_prefix": "", "bot_wxid": "fixture-bot"}
    def card(title, url):
        return f"<msg><appmsg><title>{title}</title><type>80</type><url>{url}</url></appmsg></msg>"

    assert reader.trigger("fixture", card("Music", "https://example.org/music"), None, base=49) == (
        "[\u5206\u4eab: Music] https://example.org/music", (), "")
    for title, url in (("", "https://example.org/music"), ("Music", ""), ("Music", "https://"),
                       ("Music", "file:///sample")):
        assert reader.trigger("fixture", card(title, url), None, base=49) is None
