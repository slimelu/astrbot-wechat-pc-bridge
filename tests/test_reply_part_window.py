from tests.bridge_fixtures import peer_key
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import WSMsgType

import bridge as bridge_module
from bridge import Bridge
from id_map import IdMap


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_numbered_reply_window_is_bound_to_confirmed_batch(monkeypatch, private):
    group = "test-contact" if private else "10000001@chatroom"
    config = dict(bot_wxid="test-bot", bot_self_id=1000, owner_wxids={},
                  allowed_groups=[] if private else [group], reply_window_sec=180)
    ids = IdMap(":memory:", config)
    sender = Mock(send=AsyncMock(return_value=True))
    bridge = Bridge(config, ids, Mock(unique_title=Mock(return_value="mock"), display_name=Mock(return_value="Member"), owners={}, cards={}), sender)
    if private:
        bridge.private_status = Mock(return_value="approved")
    gid = ids.to_num("user" if private else "group", group)
    bridge.inbound[peer_key(bridge, group)] = 0
    bridge.remember(bridge.message(123, group, group, 0, "source"))
    now = 178
    real_time = bridge_module.time
    monkeypatch.setattr(bridge_module, "time", SimpleNamespace(
        monotonic=lambda: now, time=real_time.time, time_ns=real_time.time_ns,
    ))
    monkeypatch.setattr(bridge_module, "monotonic", lambda: now)

    queue = asyncio.Queue()
    receipts = asyncio.Queue()
    task = asyncio.create_task(bridge.deliver(
        SimpleNamespace(send_json=receipts.put), queue,
    ))

    async def request(batch=None, index=None, total=4):
        text = f"part {batch[0] if batch else 'ordinary'} {index}"
        params = {
            "user_id" if private else "group_id": gid,
            "message": [dict(type="text", data=dict(text=text))],
        }
        if batch:
            params["wx_reply_part"] = [batch, index, total]
        if index == 1:
            params["message"].insert(0, dict(type="reply", data=dict(id="123")))
        frame = Mock(type=WSMsgType.TEXT)
        action = "send_private_msg" if private else "send_group_msg"
        frame.json.return_value = dict(action=action, params=params, echo=text)

        async def frames():
            yield frame

        class Socket:
            __aiter__ = staticmethod(frames)
            send_json = receipts.put

        await bridge.receive(Socket(), queue)
        return await asyncio.wait_for(receipts.get(), 1)

    a, b, c = "a" * 32, "b" * 32, "c" * 32
    try:
        assert (await request(a, 2))["retcode"] == 1403
        first = await request(a, 1)
        assert first["retcode"] == 0 and first["data"]["message_id"]
        sender.send.return_value = False
        assert (await request(c, 1))["retcode"] == 1500
        sender.send.return_value = True
        assert (await request(b, 1))["retcode"] == 0
        now = 181
        assert (await request())["retcode"] == 1403
        assert (await request(c, 2))["retcode"] == 1403
        assert (await request(a, 3))["retcode"] == 1403
        second = await request(a, 2)
        assert second["retcode"] == 0 and second["data"] != first["data"]
        assert (await request(a, 2))["retcode"] == 1403
        assert (await request(b, 2))["retcode"] == 0
        assert len(bridge.sends) == 4
        now = 193
        assert (await request(a, 3))["retcode"] == 1403
        assert sender.send.await_count == 5
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        ids.db.close()
