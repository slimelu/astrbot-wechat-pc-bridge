import asyncio
import hashlib
import sqlite3
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import zstandard

import pytest


BRIDGE_ROOT = Path(__file__).resolve().parents[1]
GROUP = "10000010@chatroom"
OWNER = "fixture-owner"
FRIEND = "fixture-friend"
BOT = "fixture-bot"
CONFIG = dict(bot_wxid=BOT, bot_self_id=100, owner_wxids={OWNER: 10000001},
              allowed_groups=[GROUP], allowed_private_wxids=[FRIEND],
              poll_interval_sec=0, coalesce_window_sec=0, trigger_prefix="/wx")


@pytest.fixture
def bridge_modules():
    import bridge
    import wx_reader
    from id_map import IdMap

    return bridge, wx_reader, IdMap


@pytest.mark.parametrize("chat", [GROUP, OWNER, FRIEND])
@pytest.mark.parametrize("compressed,numbered", [(False, False), (True, True)])
def test_reader_to_bridge_in_place_recall(bridge_modules, tmp_path, monkeypatch, chat, compressed, numbered):
    bridge_module, reader_module, id_map = bridge_modules
    sender = OWNER if chat in (GROUP, OWNER) else FRIEND
    db = sqlite3.connect(":memory:", check_same_thread=False)
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    db.executescript(f"""CREATE TABLE Name2Id(user_name);
        CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, sort_seq, server_id, local_type,
            create_time, real_sender_id, message_content, compress_content, source);""")
    db.execute("INSERT INTO Name2Id VALUES (?)", (sender,))
    now = int(time.time())
    db.execute(f"INSERT INTO {table} VALUES (1,?,4001,1,?,1,'fixture original',NULL,NULL)", ((now - 1) * 1000, now - 1))
    reader = reader_module.Reader(tmp_path, CONFIG)
    shard = "message/message_0.db"
    reader.points[shard, chat] = (0, 0)
    reader.shards = lambda: [shard]
    revision = 1
    monkeypatch.setattr(reader_module, "fingerprint",
                        lambda path: (revision, 1) if path.name == "message_0.db" else None)
    monkeypatch.setattr(reader_module, "snapshot", lambda *args: nullcontext(db))
    bridge = bridge_module.Bridge(CONFIG, id_map(":memory:", CONFIG), reader, Mock())
    bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())

    async def tick():
        with monkeypatch.context() as patch:
            patch.setattr(bridge_module.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await bridge.poll()

    async def queued_event(message_id):
        frame = SimpleNamespace(type=bridge_module.WSMsgType.TEXT, json=lambda: {
            "echo": "queued-reply",
            "action": "send_group_msg" if chat == GROUP else "send_private_msg",
            "params": {
                ("group_id" if chat == GROUP else "user_id"): bridge.ids.to_num(
                    "group" if chat == GROUP else "user", chat
                ),
                "message": "fixture queued reply",
                "wx_trigger_message_ids": [message_id],
            },
        })

        async def frames():
            yield frame

        if numbered:
            params = frame.json()["params"]
            params["wx_reply_part"] = ["a" * 32, 1, 2]
            request = dict(frame.json(), params=params)
            frame.json = lambda: request
        queue = asyncio.Queue()
        socket = type("Socket", (), {"__aiter__": staticmethod(frames),
                                     "send_json": bridge.ws.send_json})()
        await bridge.receive(socket, queue)
        return queue

    try:
        asyncio.run(tick())
        original = bridge.ws.send_json.await_args.args[0]
        queue = asyncio.run(queued_event(original["message_id"]))
        assert queue.qsize() == 1
        xml = ('<sysmsg type="revokemsg"><revokemsg><content>"测试用户" 撤回了一条消息</content>'
               '<revoketime>0</revoketime></revokemsg></sysmsg>')
        db.execute(f"""UPDATE {table} SET local_type=10000, message_content=?
            WHERE local_id=1""", ('<sysmsg type="revokemsg"><revokemsg><newmsgid>4001</newmsgid>'
                                  '<content>fixture</content></revokemsg></sysmsg>',))
        revision += 1
        asyncio.run(tick())
        assert bridge.ws.send_json.await_count == 1
        db.executemany(f"INSERT INTO {table} VALUES (?, ?, 0, 10000, ?, 0, 'fixture system row', NULL, NULL)",
                       ((local, now * 1000 + local, now) for local in range(2, 44)))
        column = "compress_content" if compressed else "message_content"
        payload = zstandard.ZstdCompressor().compress(xml.encode()) if compressed else xml
        db.execute(f"""UPDATE {table} SET local_type=10000, real_sender_id=0, {column}=?
            WHERE local_id=1""", (payload,))
        revision += 1
        # The original cursor is already committed. The notice must retry if sending fails.
        bridge.ws.send_json.side_effect = OSError
        asyncio.run(tick())
        bridge.ws.send_json.side_effect = None
        asyncio.run(tick())
        revision += 1
        asyncio.run(tick())
        assert bridge.ws.send_json.await_count == 3
        recall = bridge.ws.send_json.await_args.args[0]
        assert recall["post_type"] == "notice"
        assert recall["message_id"] == original["message_id"]
        assert recall["user_id"] == original["user_id"]
        if sender == OWNER:
            assert recall["user_id"] == 10000001
        if chat == GROUP:
            assert recall["notice_type"] == "group_recall"
            assert recall["operator_id"] == recall["user_id"]
            assert recall["group_id"] == original["group_id"]
        else:
            assert recall["notice_type"] == "friend_recall"
            assert "group_id" not in recall

        bridge.sender.send = AsyncMock()
        bridge.reader.names[chat] = "fixture title"
        receipt = asyncio.run(bridge.send_action(queue.get_nowait()))
        bridge.sender.send.assert_not_awaited()
        assert receipt["echo"] == "queued-reply"
        assert receipt["retcode"] == 1403
    finally:
        bridge.ids.db.close()
        db.close()
