import asyncio
import time
import hashlib
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import zstandard

from bridge import Bridge
from id_map import IdMap
from wx_reader import Reader

BOT, OWNER, FRIEND, GROUP = "wxid_example_1", "wxid_example_4", "wxid_example_2", "10000002@chatroom"
CONFIG = dict(bot_wxid=BOT, bot_self_id=100, owner_wxids={OWNER: 101},
              allowed_groups=[GROUP], allowed_private_wxids=[FRIEND],
              poll_interval_sec=0.01, trigger_prefix="/wx ")


def token(who):
    return chr(36) + "{" + who + "}"


def pat(actor=FRIEND, target=BOT, chat=GROUP, suffix="", explicit=None):
    template = f"&lt;_wc_custom_link_ key='x'&gt;\"{token(actor)}\"&lt;/_wc_custom_link_&gt; 拍了拍 \"{token(target)}\"{suffix}"
    suffix_tag = f"<patsuffix>{explicit}</patsuffix>" if explicit is not None else ""
    return (f"<fromusername><![CDATA[{actor}]]></fromusername>"
            f"<pattedusername><![CDATA[{target}]]></pattedusername>"
            f"<chatusername><![CDATA[{chat}]]></chatusername>"
            f"<template><![CDATA[{template}]]></template>{suffix_tag}")


def app(info):
    return f"<msg><appmsg><type>62</type><patinfo>{info}</patinfo></appmsg></msg>"


@pytest.mark.parametrize("column", ["message_content", "compress_content"])
def test_reader_handles_records_missing_db_sender_and_zstd(tmp_path, column):
    reader = Reader(tmp_path, CONFIG)
    reader.remarks[FRIEND] = "私密备注"
    reader.nicknames = {FRIEND: "朋友" + token(BOT), BOT: "示例助手", OWNER: "号主"}
    table = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()
    with sqlite3.connect(":memory:") as db:
        db.executescript(f"""CREATE TABLE Name2Id (user_name TEXT);
            CREATE TABLE {table} (local_id INTEGER PRIMARY KEY, sort_seq INTEGER,
                server_id INTEGER, local_type INTEGER, create_time INTEGER, real_sender_id INTEGER,
                message_content, compress_content, source);""")
        records = "<records>" + "".join(
            f"<record>{item}</record>" for item in (
                pat(suffix="的小脑袋"), pat(OWNER, FRIEND), pat(BOT, FRIEND),
                pat(chat="<different_group_wxid>"), pat(suffix="的尾巴", explicit="的尾巴"),
            )
        ) + "</records>"
        for row, xml, kind in (
            (1, app(records), (62 << 32) | 49),
            (2, app(pat()), 49),
            (3, app(pat()), (57 << 32) | 49),
            (4, '<!DOCTYPE msg [<!ENTITY x "entity">]>' + app(pat()), (62 << 32) | 49),
        ):
            data = zstandard.ZstdCompressor().compress(xml.encode()) if row == 1 else xml
            db.execute(f"""INSERT INTO {table}(local_id,sort_seq,server_id,local_type,create_time,
                        real_sender_id,{column}) VALUES(?,?,?,?,?,?,?)""",
                       (row,row,row,kind,int(time.time()),999,data))
        reader.points[("shard", GROUP)] = (0, 0)
        events, points, _ = reader.messages(db, "shard")
        assert len({event[0] for event in events}) == len(events) == 4
        assert [event[4].suffix for event in events] == ["的小脑袋", "", "的尾巴", ""]
        assert events[0][4].text == "朋友" + token(BOT) + " 拍了拍 示例助手的小脑袋"
        reader.points.update(points)
        assert reader.messages(db, "shard")[0] == []


def test_bridge_routes_pats_and_filters_private_and_group(tmp_path):
    from wx_reader import MessageRow, Pat
    unknown = "<unknown_wxid>"
    rows = [
        ("unknown", unknown, unknown, BOT),
        ("private_self", FRIEND, FRIEND, FRIEND),
        ("private", FRIEND, FRIEND, BOT),
        ("group_observation", GROUP, OWNER, OWNER),
        ("group_reply", GROUP, FRIEND, BOT),
        ("unlisted", "<other>@chatroom", FRIEND, BOT),
    ]

    async def run():
        ids = IdMap(":memory:", CONFIG)
        reader = Reader(tmp_path, CONFIG)
        reader.nicknames = {FRIEND: "朋友", OWNER: "号主"}
        commit = Mock()
        reader.poll = Mock(return_value=([
            MessageRow(key, room, actor, 123, Pat(target, "拍了拍示例助手", ""))
            for key, room, actor, target in rows
        ], commit))
        bridge = Bridge(CONFIG, ids, reader, Mock())
        bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())
        with patch("bridge.wx_media.cleanup_media"), patch("bridge.asyncio.sleep", side_effect=asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await bridge.poll()
        sent = [call.args[0] for call in bridge.ws.send_json.await_args_list]
        assert [event["sub_type"] for event in sent] == ["poke", "wx_pat_observation", "poke"]
        assert sent[0]["target_id"] == sent[2]["target_id"] == CONFIG["bot_self_id"]
        assert "group_id" not in sent[0] and "group_id" in sent[2]
        assert sent[0]["sender_name"] == "朋友"
        assert list(bridge.inbound) == [("private", ids.to_num("user", FRIEND)), ("group", ids.to_num("group", GROUP))]
        assert bridge.system_queue.qsize() == 1
        assert set(bridge.seen) == {row[0] for row in rows}
        commit.assert_called_once()

    asyncio.run(run())


def wechat_notice(*, group=False, sub_type="poke"):
    kind = "GroupMessage" if group else "FriendMessage"
    peer = "301" if group else "101"
    client = SimpleNamespace(_wsr_api_clients={"100": object()})
    meta = SimpleNamespace(id="wechat", name="aiocqhttp")
    platform = SimpleNamespace(meta=lambda: meta, get_client=lambda: client)
    bridge = SimpleNamespace(accounts={("wechat", "100"): SimpleNamespace(bot_id="bot")},
                             platforms={"wechat": (platform, client)})
    target = SimpleNamespace(bot_id="bot")
    controller = SimpleNamespace(_terminated=False, native_types=SimpleNamespace(event=SimpleNamespace),
        context=SimpleNamespace(get_platform_inst=lambda _: platform),
        session=SimpleNamespace(application=SimpleNamespace(state="running"),
                                bridge=SimpleNamespace(groups=bridge) if group else bridge),
        settings=SimpleNamespace(targets=(), private_target=Mock(return_value=target),
                                 group_target=Mock(return_value=target)))
    raw = dict(post_type="notice", notice_type="notify", sub_type=sub_type, user_id=101,
               self_id=100, target_id=100, time=12345, sender={"nickname": "Tester"})
    if group:
        raw["group_id"] = 301
    message_type = SimpleNamespace(value=kind)
    event = SimpleNamespace(message_obj=SimpleNamespace(raw_message=raw, self_id=100, type=message_type,
                sender=SimpleNamespace(user_id=101), group_id=peer if group else "", session_id=peer),
        platform_meta=meta, session=SimpleNamespace(platform_id="wechat", platform_name="wechat",
                message_type=message_type, session_id=peer),
        bot=client, unified_msg_origin=f"wechat:{kind}:{peer}")
    return controller, event






