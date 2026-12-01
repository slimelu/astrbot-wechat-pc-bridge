import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import WSMsgType

import bridge as bridge_module
from bridge import Bridge
from id_map import IdMap
from wx_sender import Sender


GROUP = "10000002@chatroom"
OTHER_GROUP = "10000003@chatroom"
OWNER = "test-owner"
CONTACT = "test-contact"
BOT = "test-bot"
BATCH = "a" * 32
TEXT = {"type": "text", "data": {"text": "schedule reminder"}}
AT = {"type": "at", "data": {"qq": "10000001"}}
IMAGE = {"type": "image", "data": {"file": "image-test.png"}}
VIDEO = {"type": "video", "data": {"file": "video-test.mp4"}}
QUOTE = {"type": "reply", "data": {"id": "10000003"}}


@pytest.fixture
def bridge_context(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    real_time = bridge_module.time
    monotonic = lambda: clock.now
    monkeypatch.setattr(bridge_module, "time", SimpleNamespace(
        monotonic=monotonic, time=real_time.time, time_ns=real_time.time_ns,
    ))
    monkeypatch.setattr(bridge_module, "monotonic", monotonic)
    config = dict(bot_wxid=BOT, bot_self_id=10000001, owner_wxids={OWNER: 10000003},
                  allowed_private_wxids=[CONTACT], allowed_groups=[GROUP],
                  reply_window_sec=30, coalesce_window_sec=0)
    ids = IdMap(":memory:", config)
    sender = Mock(send=AsyncMock(return_value=True))
    reader = Mock(unique_title=Mock(return_value="Chat"), display_name=Mock(return_value="Member"))
    bridge = Bridge(config, ids, reader, sender)
    yield bridge, clock
    ids.db.close()


async def receive(bridge, queue, pending, target, message, *, source="cron",
                  trigger_ids=None, action=None, part=None, receipts=None):
    private = not target.endswith("@chatroom")
    kind = "user" if private else "group"
    params = {f"{kind}_id": bridge.ids.to_num(kind, target)}
    action = action or ("send_private_msg" if private else "send_group_msg")
    if action.endswith("_forward_msg"):
        params["messages"] = [{"type": "node", "data": {"content": message}}]
    else:
        params["message"] = message
    if source is not None:
        params["wx_proactive_source"] = source
    if trigger_ids is not None:
        params["wx_trigger_message_ids"] = trigger_ids
    if part is not None:
        params["wx_reply_part"] = part

    async def frames():
        yield SimpleNamespace(type=WSMsgType.TEXT, json=lambda: dict(
            action=action, params=params, echo=10000003,
        ))

    receipts = receipts if receipts is not None else asyncio.Queue()
    ws = type("Socket", (), dict(__aiter__=staticmethod(frames), send_json=receipts.put))()
    await bridge.receive(ws, queue)
    return receipts.get_nowait()["retcode"] if not receipts.empty() else None


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "message", "overrides", "queued"), [
    (GROUP, [TEXT, AT], {}, True),
    (OWNER, "schedule reminder", {"trigger_ids": []}, True),
    (CONTACT, [TEXT], {}, False),
    (BOT, [TEXT], {}, False),
    (OTHER_GROUP, [TEXT], {}, False),
    (GROUP, [TEXT], {"source": None}, False),
    (GROUP, [TEXT], {"source": "other"}, False),
    (GROUP, [TEXT], {"trigger_ids": [10000003]}, False),
    (GROUP, [TEXT, IMAGE], {}, False),
    (GROUP, [TEXT, VIDEO], {}, False),
    (GROUP, [TEXT, QUOTE], {}, False),
    (OWNER, [TEXT, AT], {}, False),
    (GROUP, [TEXT], {"action": "send_group_forward_msg"}, False),
    (GROUP, [TEXT], {"action": "send_msg"}, False),
])
async def test_cron_window_only_for_eligible_text_requests(
    bridge_context, target, message, overrides, queued,
):
    bridge, _ = bridge_context
    queue = asyncio.Queue()
    code = await receive(bridge, queue, {}, target, message, **overrides)
    receipt = await bridge.send_action(queue.get_nowait())
    assert code is None
    if queued:
        assert receipt["retcode"] == 0
        assert bridge.sender.send.call_args.args[-1] == 130
        assert bridge.inbound == {}
    else:
        assert receipt["retcode"] in (1400, 1403)
        bridge.sender.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cron_windows_keep_their_deadlines_and_generation(bridge_context):
    bridge, clock = bridge_context
    queue, receipts, pending = asyncio.Queue(), asyncio.Queue(), {}
    assert await receive(bridge, queue, pending, OWNER, [TEXT]) is None
    bridge.private_generation[OWNER] = 1
    assert await receive(bridge, queue, pending, GROUP, [TEXT]) is None
    clock.now = 130.0
    worker = asyncio.create_task(bridge.deliver(
        SimpleNamespace(send_json=receipts.put), queue,
    ))
    try:
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        clock.now = 131.0
        assert await receive(bridge, queue, pending, OWNER, [TEXT]) is None
        bridge.private_generation[OWNER] = 2
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        bridge.sender.send.assert_not_awaited()
        assert await receive(bridge, queue, pending, OWNER, [TEXT]) is None
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 0
        assert bridge.sender.send.call_args.args[-1] == 161.0
        guard = bridge.sender.send.call_args.kwargs["guard"]
        assert guard()
        bridge.private_generation[OWNER] = 3
        assert not guard()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_cron_continuation_cannot_change_target_payload_policy_or_deadline(bridge_context):
    bridge, clock = bridge_context
    queue, receipts, pending = asyncio.Queue(), asyncio.Queue(), {}
    worker = asyncio.create_task(bridge.deliver(
        SimpleNamespace(send_json=receipts.put), queue,
    ))
    try:
        assert await receive(bridge, queue, pending, OWNER, [TEXT], part=[BATCH, 1, 3]) is None
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 0
        await receive(bridge, queue, pending, GROUP, [TEXT], source=None, part=[BATCH, 2, 3])
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        await receive(bridge, queue, pending, OWNER, [TEXT, AT], source=None, part=[BATCH, 2, 3])
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        clock.now = 114.0
        assert await receive(bridge, queue, pending, OWNER, [TEXT],
                             source=None, part=[BATCH, 2, 3]) is None
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 0
        assert bridge.sender.send.call_args.args[-1] == 115.0
        clock.now = 115.0
        await receive(bridge, queue, pending, OWNER, [TEXT], part=[BATCH, 3, 3])
        assert (await asyncio.wait_for(receipts.get(), 1))["retcode"] == 1403
        assert bridge.sender.send.await_count == 2
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("expire", [True, False])
async def test_sender_rechecks_deadline_and_private_generation_after_lock(monkeypatch, expire):
    clock = SimpleNamespace(now=100.0, valid=True)
    monkeypatch.setattr("wx_sender.time", SimpleNamespace(monotonic=lambda: clock.now))
    sender = Sender("test-root", 0)
    sender.run_worker = AsyncMock(return_value=True)
    async with sender.lock:
        job = asyncio.create_task(sender.send(
            OWNER, "Chat", "schedule reminder", 130.0, guard=lambda: clock.valid,
        ))
        await asyncio.sleep(0)
        if expire:
            clock.now = 130.0
        else:
            clock.valid = False
    assert not await job
    sender.run_worker.assert_not_awaited()
