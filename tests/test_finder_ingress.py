import hashlib
import sqlite3
import time
from types import SimpleNamespace

import pytest

import bridge as bridge_module
from bridge import Bridge
from wx_reader import Reader


ROOM = "10000009@chatroom"
MEMBER = "fixture-member"
CONFIG = {"allowed_groups": [ROOM], "bot_wxid": "fixture-bot", "bot_self_id": 1,
          "trigger_prefix": "/wx "}
COVER = "https://mmbiz.qpic.cn/fixture-cover"
THUMB = "https://mmbiz.qpic.cn/fixture-thumb"
PHOTOS = ["https://mmbiz.qpic.cn/fixture-page-a", "https://mmbiz.qpic.cn/fixture-page-b"]
VIDEO = "https://finder.video.qq.com/fixture-video"


def card(media_type):
    first = PHOTOS[0] if media_type == 2 else VIDEO
    return (f"<appmsg><type>51</type><finderFeed><nickname>样例作者</nickname>"
            f"<desc>样例文案 {COVER}</desc><mediaList><media><mediaType>{media_type}</mediaType>"
            f"<coverUrl>{COVER}</coverUrl><thumbUrl>{THUMB}</thumbUrl><url>{first}</url>"
            "<videoPlayDuration>16</videoPlayDuration></media>"
            f"<media><mediaType>2</mediaType><url>{PHOTOS[1]}</url></media>"
            "</mediaList></finderFeed></appmsg>")


def read_rows(reader, entries):
    table = "Msg_" + hashlib.md5(ROOM.encode()).hexdigest()
    reader.points[("fixture-shard", ROOM)] = (0, 0)
    with sqlite3.connect(":memory:") as db:
        db.executescript("CREATE TABLE Name2Id (user_name TEXT);"
                         f"CREATE TABLE {table} (local_id,sort_seq,server_id,local_type,create_time,"
                         "real_sender_id,message_content,compress_content,source,packed_info_data);")
        db.execute("INSERT INTO Name2Id VALUES (?)", (MEMBER,))
        for seq, (kind, body) in enumerate(entries, 1):
            db.execute(f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, 1, ?, NULL, NULL, NULL)",
                       (seq, seq, seq, (kind << 32) | 49, int(time.time()), body))
        rows, _, pending = reader.messages(db, "fixture-shard")
    assert not pending
    return rows


@pytest.fixture
def bridge(tmp_path):
    from id_map import IdMap

    config = {**CONFIG, "owner_wxids": {}}
    ids = IdMap(":memory:", config)
    try:
        yield Bridge(config, ids, Reader(tmp_path, config), SimpleNamespace())
    finally:
        ids.db.close()


def make_event(bridge, row):
    _, group, user, created, text, mentions, server_id, reply_id, *media = row
    media += [None] * (5 - len(media))
    event = bridge.message(server_id + 10, group, user, created, text, mentions, reply_svrid=reply_id,
                           image=media[0], quote_meta=media[1], ref_image=media[2],
                           wx_video=media[3], finder_meta=media[4])
    bridge.remember(event, group, server_id)
    return event


def test_direct_gallery_keeps_urls_outside_onebot_message_and_get_msg(bridge):
    event = make_event(bridge, read_rows(bridge.reader, [(51, card(2))])[0])
    public = bridge_module.public_message(event)
    assert public["wx_finder"] is True
    assert public["message"] == [{"type": "text", "data": {"text": "[视频号：样例作者｜样例文案]"}}]
    assert not any(url in str(public) for url in [COVER, THUMB, *PHOTOS])
    assert bridge.query_events("get_msg", {"message_id": event["message_id"]}) == public
    info = bridge.query("get_wx_finder", {"message_id": event["message_id"], "quoted": False}, ROOM)
    assert info == {"kind": "images", "author": "样例作者", "description": "样例文案", "duration": 16,
                    "cover_urls": [COVER, THUMB], "image_urls": PHOTOS}


@pytest.mark.parametrize("format_name", ["nested", "escaped", "bare", "database", "no-id"])
def test_cold_quote_preserves_video_card_without_exposing_video_url(bridge, format_name):
    feed = card(4).split("<finderFeed>")[1].split("</finderFeed>")[0]
    content = {"nested": f"<content><msg>{card(4)}</msg></content>",
               "escaped": f"<content><![CDATA[{card(4)}]]></content>",
               "bare": f"<content><msg><finderFeed>{feed}</finderFeed></msg></content>",
               "database": "<content>占位</content>",
               "no-id": f"<content>{card(4)}</content>"}[format_name]
    server_id = "" if format_name == "no-id" else "<svrid>1</svrid>"
    reply = ("<appmsg><type>57</type><title>看看</title><refermsg>"
             f"<type>49</type>{server_id}{content}</refermsg></appmsg>")
    rows = read_rows(bridge.reader, [(51, card(4)), (57, reply)])
    event = make_event(bridge, rows[1])
    if not server_id:
        assert "wx_reply_finder" not in bridge_module.public_message(event)
        return
    assert bridge_module.public_message(event)["wx_reply_finder"] is True
    assert "https://" not in str(bridge_module.public_message(event))
    if server_id:
        reply_id = event["message"][0]["data"]["id"]
        assert "样例文案" in str(bridge.query_events("get_msg", {"message_id": reply_id}))
    info = bridge.query("get_wx_finder", {"message_id": event["message_id"], "quoted": True}, ROOM)
    assert info["kind"] == "video"
    assert info["cover_urls"] == [COVER, THUMB]
    assert info["image_urls"] == []
    assert VIDEO not in str(info)


def test_card_keeps_only_expected_https_hosts(bridge):
    unsafe = card(2).replace(COVER, "https://mmbiz.qpic.cn.fixture.invalid/hidden")
    unsafe = unsafe.replace(THUMB, "https://fake@mmbiz.qpic.cn/hidden")
    unsafe = unsafe.replace(PHOTOS[0], "http://mmbiz.qpic.cn/hidden")
    event = make_event(bridge, read_rows(bridge.reader, [(51, unsafe)])[0])
    info = bridge.query("get_wx_finder", {"message_id": event["message_id"]}, ROOM)
    assert info["cover_urls"] == []
    assert info["image_urls"] == PHOTOS[1:]
