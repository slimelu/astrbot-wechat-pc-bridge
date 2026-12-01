import hashlib
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from bridge import Bridge
from wx_reader import Reader, quote

GROUP = "10000001@chatroom"
BOT = "wxid_example_1"
USER = "wxid_example_3"
CONFIG = {"allowed_groups": [GROUP], "bot_wxid": BOT, "bot_self_id": 100,
          "trigger_prefix": "/wx "}
VIDEO_XML = '<msg><videomsg aeskey="fixture-secret" playlength="16" length="958857"/></msg>'
DIGEST = hashlib.md5(b"example video").hexdigest()


@pytest.mark.parametrize(("kind", "markup", "label"), [
    (43, '<videomsg aeskey="fixture-secret" />', '[视频]'),
    (34, '<voicemsg aeskey="fixture-secret" />', '[语音]'),
    (48, '<location x="test" />', '[位置]'),
    (42, '<card username="test" />', '[名片]'),
    (62, '<videomsg aeskey="fixture-secret" />', '[视频]'),
])
def test_quoted_media_is_replaced_with_label(kind, markup, label):
    ref = ET.fromstring(f"<refermsg><type>{kind}</type><svrid>8</svrid>"
                        f"<content><![CDATA[{markup}]]></content></refermsg>")
    assert quote(ref, "看一下", lambda _: "群友")[2][2] == label


@pytest.mark.parametrize(("fields", "label"), [
    ("<nickname> 测试作者 </nickname><desc> 看     这里 </desc>", "[视频号：测试作者｜看 这里]"),
    ("<desc> 看这里 </desc>", "[视频号：看这里]"),
    ("", "[视频号]"),
])
def test_finder_card_exposes_only_display_fields(tmp_path, fields, label):
    reader = Reader(tmp_path, CONFIG)
    card = (f"<msg><appmsg><type>51</type><finderFeed>{fields}"
            "<feedId>fixture-secret</feedId></finderFeed></appmsg></msg>")
    assert reader.trigger(USER, card, None, 49, 51) == (label, (), "")


def test_video_onebot_payload_has_cover_without_mp4(tmp_path, monkeypatch):
    import wx_media

    monkeypatch.setattr(wx_media, "DATA", tmp_path / "bridge")
    root = tmp_path / "account/db_storage"
    created = int(time.time())
    month = time.strftime("%Y-%m", time.localtime(created))
    source = root.parent / "msg/video" / month / (DIGEST + "_thumb.jpg")
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\xff\xd8\xff\xd9")
    reader = Reader(root, CONFIG)
    table = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()
    reader.points[("shard", GROUP)] = (0, 0)
    with sqlite3.connect(":memory:") as db:
        db.executescript(f"CREATE TABLE Name2Id (user_name TEXT);"
                         f"CREATE TABLE {table} (local_id, sort_seq, server_id, local_type, create_time,"
                         "real_sender_id, message_content, compress_content, source, packed_info_data);")
        db.execute("INSERT INTO Name2Id VALUES (?)", (USER,))
        db.execute(f"INSERT INTO {table} VALUES (320,320,10,43,?,1,?,NULL,NULL,?)",
                   (created, f"{USER}:\n{VIDEO_XML}", DIGEST.encode()))
        rows, _, pending = reader.messages(db, "shard")
        reader.points[("shard", GROUP)] = (320, 320)
        reply = ('<appmsg><type>57</type><title>看看</title><refermsg><type>43</type><svrid>10</svrid>'
                 f'<content><![CDATA[{VIDEO_XML}]]></content></refermsg></appmsg>')
        db.execute(f"INSERT INTO {table} VALUES (321,321,11,?, ?,1,?,NULL,NULL,NULL)",
                   ((57 << 32) | 49, created, reply))
        replies, _, _ = reader.messages(db, "shard")
    assert not pending
    assert len(rows) == 1
    row = rows[0]
    # Use the real message builder with only the identity mapping mocked.
    from id_map import IdMap

    config = {**CONFIG, "owner_wxids": {}}
    bridge = Bridge(config, IdMap(":memory:", config), reader, SimpleNamespace())
    event = bridge.message(1, GROUP, USER, created, row[4], wx_video=row[11])
    assert event["message"] == [{"type": "text", "data": {"text": "[视频 16秒]"}}]
    assert "fixture-secret" not in str(event)
    info = event["wx_video"]
    assert info["duration"] == 16
    assert info["size"] == 958857
    assert Path(info["cover"]).name.endswith("_thumb.jpg")
    assert Path(info["cover"]).read_bytes() == source.read_bytes()
    assert {Path(path).name for path in info["paths"]} == {DIGEST + ".mp4", DIGEST + "_raw.mp4"}
    assert not any(Path(path).exists() for path in info["paths"])

    # An explicit reply still carries the original metadata when the bridge cache is cold.
    reply = replies[0]
    event = bridge.message(2, GROUP, USER, created, reply[4], reply_svrid=reply[7],
                           quote_meta=reply[9])
    assert event["message"][0]["type"] == "reply"
    assert event["wx_reply_video"] == info
    assert "wx_video" not in event
    assert "fixture-secret" not in str(event)

