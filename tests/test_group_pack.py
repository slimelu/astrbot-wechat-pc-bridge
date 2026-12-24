import asyncio
import time
from unittest.mock import Mock

import pytest

import wx_desktop
from . import test_wechat_bridge as bridge_tests
from .test_wechat_bridge import GROUP, USER
from .bridge_fixtures import peer_key, send_request


@pytest.mark.parametrize("name,value,expected", [
    ("Chromium internal source URL", None, None),
    ("Chromium internal source URL", b"source", [(13, b"original"), (0xC001, b"source")]),
    ("PNG", None, None),
    ("PNG", b"", None),
    ("vscode-editor-data", b"", None),
    ("HTML Format", None, None),
    ("Preferred DropEffect", b"\x02\0\0\0", None),
])
def test_clipboard_snapshot(monkeypatch, name, value, expected):
    desktop = Mock()
    desktop.EnumClipboardFormats.side_effect = [13, 0xC001, 0]

    def format_name(_fmt, buffer, _length):
        buffer.value = name
        return len(name)

    desktop.GetClipboardFormatNameW.side_effect = format_name
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    read = Mock(side_effect=lambda fmt, **_: b"original" if fmt == 13 else value)
    monkeypatch.setattr(wx_desktop, "_read_hglobal", read)
    assert wx_desktop._snapshot_clipboard() == expected
    desktop.EmptyClipboard.assert_not_called()


@pytest.mark.parametrize("handle", [0, 1])
def test_unavailable_clipboard_handles(monkeypatch, handle):
    monkeypatch.setattr(wx_desktop, "user32", Mock(GetClipboardData=Mock(return_value=handle)))
    monkeypatch.setattr(wx_desktop, "kernel", Mock(GlobalLock=Mock(return_value=0)))
    assert wx_desktop._read_hglobal(13) is None


@pytest.mark.parametrize("formats,expected", [
    ([13, 14], None), ([13, 2], None), ([13, 2, 8], [(13, b"x"), (8, b"x")]),
    ([2, 17], [(17, b"x")]), ([13, 0x80], None),
])
def test_only_synthesizable_standard_bitmap_can_be_skipped(monkeypatch, formats, expected):
    desktop = Mock()
    desktop.EnumClipboardFormats.side_effect = [*formats, 0]
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    monkeypatch.setattr(wx_desktop, "_read_hglobal", lambda *args, **kwargs: b"x")
    assert wx_desktop._snapshot_clipboard() == expected
    desktop.EmptyClipboard.assert_not_called()


def test_zero_size_marker_distinct_from_unreadable_handle(monkeypatch):
    desktop = Mock(GetClipboardData=Mock(return_value=1))
    kernel = Mock(GlobalLock=Mock(return_value=0), GlobalSize=Mock(return_value=0))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    monkeypatch.setattr(wx_desktop, "kernel", kernel)
    assert wx_desktop._read_hglobal(0xC001) == b""
    kernel.GlobalSize.return_value = 10
    assert wx_desktop._read_hglobal(0xC001) is None


def test_zero_byte_clipboard_handle_is_unavailable(monkeypatch):
    desktop = Mock(GetClipboardData=Mock(return_value=1))
    kernel = Mock(GlobalLock=Mock(return_value=123), GlobalSize=Mock(return_value=0))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    monkeypatch.setattr(wx_desktop, "kernel", kernel)
    assert wx_desktop._read_hglobal(13) is None
    kernel.GlobalUnlock.assert_called_once_with(1)


def test_group_and_private_display_names():
    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    reader = bridge.reader
    reader.names[USER] = reader.remarks[USER] = "私密备注"
    reader.nicknames[USER] = "公开昵称"
    reader.cards[GROUP, USER] = "本群名片"
    assert bridge.member(GROUP, USER)["nickname"] == "本群名片"
    assert bridge.user(USER)["nickname"] == "私密备注"
    reader.cards.clear()
    assert bridge.member(GROUP, USER)["nickname"] == "公开昵称"
    reader.nicknames.clear()
    assert bridge.member(GROUP, USER)["nickname"] == "群友"
    assert bridge.user("wxid_example_5")["nickname"] == "好友"


def test_one_long_request_charges_once_for_all_confirmed_bubbles():
    async def run():
        case = bridge_tests.DeliveryV11Tests()
        bridge = case.bridge_for(dict(coalesce_window_sec=0, max_sends_per_5min=1))
        until = time.monotonic() + 5
        replies = await case.responses(bridge, [(1, GROUP, until, "甲" * 3200),
                                                (2, GROUP, until, "后续")])
        assert [reply["retcode"] for reply in replies] == [0, 1403]
        assert "".join(call.args[2] for call in bridge.sender.send.await_args_list) == "甲" * 3200
        assert len(bridge.sends) == 1

    asyncio.run(run())



@pytest.mark.parametrize("reason", ["input_active", "clipboard_busy", "window_missing"])
def test_text_before_skipped_meme_sends_once_and_counts_once(reason, monkeypatch):
    from unittest.mock import AsyncMock

    async def run():
        case = bridge_tests.DeliveryV11Tests()
        bridge = case.bridge_for(dict(coalesce_window_sec=0, max_sends_per_5min=1))
        bridge.sender.lock = asyncio.Lock()
        monkeypatch.setattr(wx_desktop, "check_send_idle", Mock(return_value=(False, reason)))
        until = time.monotonic() + 5
        reply, = await case.responses(bridge, [(1, GROUP, until, "",
            [("text", "正文"), ("images", ["base64://AAAA"])], time.monotonic(), 0)])
        assert reply["retcode"] == 0 and reply["data"]["wx_partial_delivery"]
        assert reply["data"]["wx_media_deferred"] == reason
        cached = bridge.cache[reply["data"]["message_id"]]
        assert cached["message"] == [{"type": "text", "data": {"text": "正文"}}]
        bridge.sender.send.assert_awaited_once()
        assert len(bridge.sends) == 1

    asyncio.run(run())


@pytest.mark.asyncio
async def test_requested_image_worker_rejection_reports_failed_notice(monkeypatch):
    bridge = bridge_tests.DeliveryV11Tests().bridge_for(sent=False)
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    monkeypatch.setattr(wx_desktop, "check_send_idle", Mock(return_value=(True, "idle")))
    from onebot_protocol import ImageGateDeferred
    from unittest.mock import AsyncMock

    bridge.deliver_images = AsyncMock(side_effect=ImageGateDeferred("clipboard_busy"))
    chain = [{"type": "image", "data": {"file": "base64://AAAA", "dsh_requested_image": True}}]
    request = send_request(bridge, GROUP, chain)
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == 1500
    assert receipt["data"]["dsh_requested_image_deferred"] == "clipboard_busy"
    repeated = await bridge.send_action(request)
    assert repeated["retcode"] == 1500
    bridge.sender.send.assert_awaited_once()
    assert not bridge.sends


def test_round_is_charged_when_cancelled_after_first_confirmed_bubble():
    from unittest.mock import AsyncMock

    async def run():
        bridge = bridge_tests.DeliveryV11Tests().bridge_for(dict(coalesce_window_sec=0))
        queue = asyncio.Queue()
        second_bubble = asyncio.Event()
        launch_count = 0

        async def send(*args, **kwargs):
            nonlocal launch_count
            launch_count += 1
            if launch_count == 1:
                return True
            second_bubble.set()
            await asyncio.Future()

        bridge.sender.send = AsyncMock(side_effect=send)
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        queue.put_nowait(bridge.queue_send(send_request(bridge, GROUP, "甲" * 2000, echo=1)))
        task = asyncio.create_task(bridge.deliver(Mock(send_json=AsyncMock()), queue))
        try:
            await asyncio.wait_for(second_bubble.wait(), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(bridge.sends) == 1

    asyncio.run(run())


@pytest.mark.asyncio
async def test_confirmed_text_before_unknown_image_is_not_retried(monkeypatch):
    from unittest.mock import AsyncMock
    bridge = bridge_tests.DeliveryV11Tests().bridge_for(sent=True)
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    monkeypatch.setattr(wx_desktop, "check_send_idle", Mock(return_value=(True, "idle")))
    from wx_sender import MediaUnconfirmed
    bridge.deliver_images = AsyncMock(side_effect=MediaUnconfirmed(5000, "ValueError"))
    request = send_request(bridge, GROUP, [{"type": "text", "data": {"text": "body"}},
                                           {"type": "image", "data": {"file": "base64://AAAA"}}])
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == 0 and receipt["data"]["wx_partial_delivery"]
    assert receipt["data"]["message_id"] and receipt["data"]["segments"]["unsent"] == []
    assert receipt["data"]["wx_media_unconfirmed"]
    assert "wx_media_deferred" not in receipt["data"]
    bridge.sender.send.assert_awaited_once()
    bridge.deliver_images.assert_awaited_once()
