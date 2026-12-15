"""Bounded decoding for untrusted WeChat message contents."""

import re
import xml.etree.ElementTree as ET

import zstandard


def decode_text(payload):
    if isinstance(payload, bytes):
        try:
            if payload.startswith(b"\x28\xb5\x2f\xfd"):
                with zstandard.ZstdDecompressor().stream_reader(payload) as stream:
                    payload = stream.read(1_048_577)
            if len(payload) > 1_048_576:
                return None
            payload = payload.decode("utf-8")
        except (UnicodeError, zstandard.ZstdError):
            return None
    return payload if isinstance(payload, str) and len(payload) <= 1_048_576 else None


class _MessageTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ET.ParseError("document types not supported")


def xml_root(text):
    try:
        return ET.fromstring(text, parser=ET.XMLParser(target=_MessageTree()))
    except ET.ParseError:
        return None


def node_with_tag(root, tag):
    return None if root is None else (root if root.tag == tag else root.find(tag))


def xml_node(text, tag):
    return node_with_tag(xml_root(text), tag)


def strip_sender_prefix(text, sender=None):
    if sender is not None:
        return text.removeprefix(f"{sender}:\r\n").removeprefix(f"{sender}:\n")
    return re.sub(r"^[\w@-]+:\r?\n", "", text, count=1, flags=re.ASCII)


class Payloads:
    """Decode each database field once and share its parsed XML root."""

    def __init__(self, *fields, sender=None):
        self.texts = [strip_sender_prefix(text.lstrip("\ufeff \t\r\n"), sender).lstrip()
                      for field in fields if (text := decode_text(field)) is not None]
        self.roots = None

    def nodes(self, tag):
        if self.roots is None:
            self.roots = [xml_root(text) if text.startswith("<") else None for text in self.texts]
        return (node for root in self.roots if (node := node_with_tag(root, tag)) is not None)

    def node(self, tag):
        return next(self.nodes(tag), None)
