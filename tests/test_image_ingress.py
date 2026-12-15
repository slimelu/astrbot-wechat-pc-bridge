"""Offline bridge regressions using generated images and isolated message tables."""

from concurrent.futures import Future
from contextlib import closing
import hashlib
from io import BytesIO
from pathlib import Path
import sqlite3
import subprocess
import time
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

from PIL import Image
import pytest

from bridge import Bridge
from id_map import IdMap
from onebot_protocol import QUERY
import wx_media
import wx_reader
from wx_reader import Reader, message_table
from .test_wechat_bridge import CONFIG, GROUP, OWNER, TABLE, USER, add, fixture


@pytest.fixture
def bridge(tmp_path):
    config = dict(CONFIG, allowed_private_wxids=[USER])
    reader = Reader(tmp_path / "database", config)
    ids = IdMap(":memory:", config)
    with closing(ids.db), reader.group_media_pool:
        app = Bridge(config, ids, reader, Mock())
        app.ws = Mock(closed=False, send_json=AsyncMock())
        yield app


def picture(fmt="PNG", size=(12, 7)):
    with BytesIO() as out:
        Image.new("RGB", size, "blue").save(out, fmt)
        return out.getvalue()


def attachment_dir(root, chat):
    folder = root / "msg/attach" / message_table(chat)[4:] / time.strftime("%Y-%m") / "Img"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def read_rows(reader, db, chat, previous=0):
    if chat != GROUP:
        db.execute(f"CREATE TABLE {message_table(chat)} AS SELECT * FROM {TABLE}")
        db.execute(f"DROP TABLE {TABLE}")
    reader.points["shard", chat] = (previous, previous * 100)
    return reader.messages(db, "shard")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [GROUP, USER])
async def test_self_image_quote_after_restart_and_scoped_history(bridge, tmp_path, chat):
    assert {"get_image", "get_friend_msg_history"} <= QUERY
    raw = picture()
    digest = hashlib.md5(raw).hexdigest()
    (attachment_dir(tmp_path, chat) / (digest + ".dat")).write_bytes(raw)
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        add(db, 1, f'<img md5="{digest}"/>', kind=3, sender=2, age=60)
        add(db, 2, "<appmsg><type>57</type><title>看看</title><refermsg><type>3</type>"
            "<svrid>1</svrid></refermsg></appmsg>", kind=49)
        assert await bridge._report_rows(bridge.ws, read_rows(bridge.reader, db, chat, 1))
    reply, question = bridge.ws.send_json.await_args.args[0]["message"]
    assert question["type"] == "text"
    mid = reply["data"]["id"]
    assert int(mid) < 0
    original = bridge.query_events("get_msg", {"message_id": mid})
    assert original["post_type"] == "message_sent"
    assert original["sender"]["user_id"] == original["user_id"] == CONFIG["bot_self_id"]
    uri = original["message"][0]["data"]["file"]
    info = bridge.query_events("get_image", {"file": uri})
    path = Path(info["file"])
    assert path.parent == wx_media.DATA / "tmp/inbound_media"
    assert path.read_bytes() == raw and info["url"] == uri
    assert bridge.query_events("get_image", {"file": path.name}) == info
    if chat == GROUP:
        assert original["group_id"] == bridge.ids.to_num("group", GROUP)
    else:
        peer = bridge.ids.to_num("user", USER)
        assert original["target_id"] == peer
        for selector in ({"message_id": int(mid)}, {"message_seq": mid}, {"message_id": mid}):
            params = dict(user_id=str(peer), count=1, **selector)
            assert bridge.query_events("get_friend_msg_history", params)["messages"] == [original]
            with pytest.raises(KeyError):
                bridge.query_events("get_friend_msg_history", dict(params, user_id=bridge.ids.to_num("user", OWNER)))
        with pytest.raises(PermissionError):
            bridge.query_events("get_friend_msg_history", {"user_id": CONFIG["bot_self_id"]})
        with pytest.raises(KeyError):
            bridge.query_events("get_image", {"file": uri, "user_id": bridge.ids.to_num("user", OWNER)})
    bridge.purge_recall(int(mid))
    with pytest.raises(KeyError):
        bridge.query_events("get_image", {"file": uri})


def file_message(root, raw, title):
    directory = root / "msg/file" / time.strftime("%Y-%m")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / title).write_bytes(raw)
    digest = hashlib.md5(raw).hexdigest()
    return (f"<appmsg><type>6</type><title>{title}</title><appattach><totallen>{len(raw)}</totallen>"
            f"<filemd5>{digest}</filemd5></appattach></appmsg>")


@pytest.mark.asyncio
@pytest.mark.parametrize(("fmt", "ext"), [
    ("JPEG", "jpeg"), ("JPEG", "JPG"), ("PNG", "png"), ("WEBP", "webp"), ("GIF", "gif"), ("BMP", "bmp"),
])
async def test_lossless_file_and_cold_quote(bridge, tmp_path, fmt, ext):
    raw = picture(fmt)
    xml = file_message(tmp_path, raw, "example." + ext)
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        add(db, 1, xml, kind=49 | (6 << 32))
        add(db, 2, "<appmsg><type>57</type><title>这是什么</title><refermsg><type>49</type>"
            f"<svrid>1</svrid><content><![CDATA[{xml}]]></content></refermsg></appmsg>", kind=49)
        direct, quote = read_rows(bridge.reader, db, USER)
    assert direct.attachment is None and direct.text == ""
    assert direct.image.parent == wx_media.DATA / "tmp/inbound_media"
    if fmt == "BMP":
        assert direct.image.suffix == ".png"
        with Image.open(direct.image) as converted, Image.open(BytesIO(raw)) as original:
            assert converted.convert("RGB").tobytes() == original.convert("RGB").tobytes()
    else:
        assert direct.image.read_bytes() == raw
    assert await bridge._report_rows(bridge.ws, [quote])
    event = bridge.ws.send_json.await_args.args[0]
    assert "wx_reply_document" not in event
    mid = event["message"][0]["data"]["id"]
    original = bridge.query_events("get_msg", {"message_id": mid})
    assert original["message"] == [{"type": "image", "data": {"file": direct.image.as_uri()}}]
    assert "example." not in str(original)


def test_invalid_files_keep_labels_and_cannot_be_queried(bridge, tmp_path):
    xml = file_message(tmp_path, b"\x89PNG\r\n\x1a\nbroken", "bad.png")
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        for i, body in enumerate((xml, xml.replace("bad.png", "../bad.png"),
                                  file_message(tmp_path, b"hello", "note.txt"),
                                  file_message(tmp_path, picture(), "real.png").replace("filemd5", "absent")), 1):
            add(db, i, body, kind=49)
        rows = read_rows(bridge.reader, db, GROUP)
    assert all(row.image is None and row.text.startswith("[文件") for row in rows)
    assert rows[2].attachment["type"] == "document"
    for locator in ("../real.png", (tmp_path / "real.png").as_uri(), "https://example.invalid/test.png"):
        with pytest.raises(KeyError):
            bridge.query_events("get_image", {"file": locator})


@pytest.mark.asyncio
async def test_forward_only_resolves_local_chat_attachments(bridge, tmp_path):
    raw = picture()
    digest = hashlib.md5(raw).hexdigest()
    other = hashlib.md5(b"different").hexdigest()
    (attachment_dir(tmp_path, GROUP) / (digest + "_t.dat")).write_bytes(bytes(v ^ 13 for v in raw))
    (attachment_dir(tmp_path, USER) / (other + ".dat")).write_bytes(raw)
    xml = ("<appmsg><type>19</type><title>聊天记录</title><recorditem><recordinfo><datalist>"
           f'<dataitem datatype="2"><fullmd5>{digest}</fullmd5></dataitem>'
           f'<dataitem datatype="2" dataid="{other}"/>'
           '<dataitem datatype="1"><datadesc>尾注</datadesc></dataitem>'
           "</datalist></recordinfo></recorditem></appmsg>")
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        add(db, 1, xml, kind=49)
        assert await bridge._report_rows(bridge.ws, read_rows(bridge.reader, db, GROUP))
    event = bridge.ws.send_json.await_args.args[0]
    params = event["message"][-1]["data"]
    def parts():
        return [item["data"]["content"][0] for item in bridge.query_events("get_forward_msg", params)["messages"]]
    image, missing, text = parts()
    assert image["type"] == "image" and text["data"]["text"] == "尾注"
    assert missing["data"]["text"] == "[图片]"
    cache = Path(bridge.query_events("get_image", image["data"])["file"])
    assert cache.read_bytes() == raw
    cache.unlink()
    assert parts()[0] == missing


@pytest.mark.parametrize("failure", ["timeout", "oversized"])
def test_wxgf_hd_failure_still_tries_normal(tmp_path, monkeypatch, failure):
    digest = "a" * 32
    folder = attachment_dir(tmp_path, GROUP)
    (folder / (digest + "_h.dat")).write_bytes(b"wxgfhd")
    (folder / (digest + ".dat")).write_bytes(b"wxgfmedium")
    png = picture()
    def ffmpeg(args, *, input, **kwargs):
        if input == b"wxgfhd":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 4)
            return subprocess.CompletedProcess(args, 0, png[:16] + b"\xff" * 8)
        assert input == b"wxgfmedium"
        return subprocess.CompletedProcess(args, 0, png)
    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: "mock")
    monkeypatch.setattr(subprocess, "run", ffmpeg)
    result = wx_media.cache_image(tmp_path, message_table(GROUP)[4:], [digest], time.time(), {})
    assert result.read_bytes() == png


def test_large_image_is_scaled_and_input_is_bounded(tmp_path):
    from wx_document import MAX_IMAGE_BYTES
    raw = picture("BMP", (2560, 2200))
    assert wx_media.MAX_IMAGE < len(raw) < MAX_IMAGE_BYTES
    file_message(tmp_path, raw, "large.bmp")
    meta = dict(title="large.bmp", size=len(raw), md5=hashlib.md5(raw).hexdigest(), created=time.time())
    with Image.open(wx_media.cache_image_file(tmp_path, meta)) as image:
        assert max(image.size) <= 2048
    assert wx_media.cache_image_file(tmp_path, dict(meta, size=MAX_IMAGE_BYTES + 1)) is None


def test_private_emoticon_uses_group_resolver(bridge, monkeypatch):
    emoji = ET.fromstring(f'<emoji md5="{"b" * 32}" cdnurl="https://example.invalid/image"/>')
    load = Mock(return_value=None)
    monkeypatch.setattr(wx_reader, "cache_emoticon", load)
    bridge.reader.cached_emoticon(emoji, group=False)
    assert load.call_args.kwargs["load_db"] == bridge.reader.emoticon_metadata
    assert emoji.get("cdnurl") in load.call_args.kwargs["urls"]


@pytest.mark.parametrize("expired", [False, True])
def test_private_pending_media_does_not_block_other_chats(bridge, monkeypatch, expired):
    reader = bridge.reader
    pending = Future()
    monkeypatch.setattr(reader, "cached_emoticon", lambda *args, **kwargs: pending)
    now = int(time.time())
    def receive(chat, index, text, kind):
        row = (index, index, index, kind, now, USER, text, None, None, None)
        return reader._read_message(None, "shard", chat, row, chat == USER, True, now)
    assert not receive(USER, 1, "<emoji/>", 47)
    assert not receive(USER, 2, "看看", 1)
    assert receive(GROUP, 3, "立即", 1)[0].text == "立即"
    assert not reader.poll()[0]
    if expired:
        monkeypatch.setattr(wx_reader.time, "monotonic", lambda: float("inf"))
    else:
        pending.set_result(wx_media.DATA / "tmp/emoticons/example.png")
    rows, commit = reader.poll()
    assert [row.server_id for row in rows] == [1, 2]
    assert (rows[0].image is None) == expired
    assert reader.poll()[0] == rows
    commit()
    assert not reader.poll()[0]


def test_private_image_worker_precedes_question_and_respects_revocation(bridge, monkeypatch, tmp_path):
    from threading import Event
    reader = bridge.reader
    gate = Event()
    raw = picture()
    digest = hashlib.md5(raw).hexdigest()
    worker = reader.cached_group_image

    def delayed(*args, **kwargs):
        assert gate.wait(timeout=3)
        return worker(*args, **kwargs)

    monkeypatch.setattr(reader, "cached_group_image", delayed)
    monkeypatch.setattr(wx_reader, "GROUP_MEDIA_WAIT", 0)
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        add(db, 1, f'<img md5="{digest}"/>', kind=3)
        add(db, 2, "看看")
        assert not read_rows(reader, db, USER)
    assert not reader.poll()[0]
    (attachment_dir(tmp_path, USER) / (digest + ".dat")).write_bytes(raw)
    gate.set()
    job, = reader.group_media_jobs.values()
    path = job.result(timeout=3)
    rows, commit = reader.poll()
    assert [row.image for row in rows] == [path, None] and rows[1].text == "看看"
    commit()
    bridge.remember(bridge.message(3, USER, USER, rows[0].created, "", image=path))
    assert bridge.query_events("get_image", {"file": path.name})["url"] == path.as_uri()
    bridge.c["allowed_private_wxids"] = []
    with pytest.raises(KeyError):
        bridge.query_events("get_image", {"file": path.name})
    with pytest.raises(PermissionError):
        bridge.query_events("get_friend_msg_history", {"user_id": bridge.ids.to_num("user", USER)})

def test_friend_page_and_exact_negative_selector(bridge):
    user_id = bridge.ids.to_num("user", USER)
    for index, chat in enumerate((USER, OWNER, USER, USER), start=1):
        bridge.remember(bridge.message(-index, chat, chat, index, "fixture"))
    def ids(**params):
        page = bridge.query_events("get_friend_msg_history", dict(user_id=str(user_id), **params))
        return [event["message_id"] for event in page["messages"]]
    assert ids(count=2) == []
    assert ids(message_id="-3") == [-3]
    assert ids(message_seq="-3", count=3) == [-1, -3]
    with pytest.raises(KeyError):
        ids(message_seq="-2")
    with pytest.raises(PermissionError):
        ids(self_id=-1)
