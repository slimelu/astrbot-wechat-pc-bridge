import unittest

from onebot_protocol import delivery_plan, redact_links
from onebot_text import sanitize_outbound, split_wechat_text


ARTICLE = "https://example.org/article/example.html"


def deliver(text):
    chain = [{"type": "text", "data": {"text": text}}]
    return "".join(part["data"]["text"] for part in delivery_plan(chain, idle=True))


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
        dirty = "https://fixture-user:fixture-value@example.org/@channel?token=fixture"
        clean = "https://example.org/@channel"
        self.assertEqual(redact_links(dirty), clean)
        self.assertEqual(deliver(f"[{dirty}]({dirty})!"), f"{clean} !")
        self.assertEqual(deliver(f"[示例]({dirty})后文"), f"示例 {clean} 后文")

    def test_redaction_covers_malformed_query(self):
        url = "https://example.org/path"
        for value in ("(fixture", "fixture)tail"):
            self.assertEqual(redact_links(f"{url}?token={value}"), url)

    def test_adjacent_links_do_not_swallow_credentials(self):
        first = "https://example.org/path_"
        dirty = "https://fixture-user:fixture-value@example.net/path"
        self.assertEqual(deliver(f"{first}[]({dirty})"), f"{first} https://example.net/path")

    def test_onebot_mention_is_outside_url(self):
        chain = [
            {"type": "text", "data": {"text": "https://example.org/path?token=fixture"}},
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
