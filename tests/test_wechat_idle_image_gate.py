import time
from unittest.mock import AsyncMock, Mock

import pytest

import wx_desktop
from onebot_protocol import delivery_plan
from .bridge_fixtures import peer_key, send_request
from . import test_wechat_bridge as bridge_tests
from .test_wechat_bridge import GROUP


@pytest.fixture
def probes(monkeypatch):
    results = {
        "_notification_blocked": None,
        "_keyboard_idle": True,
        "_display_required": False,
        "_gamepad_active": False,
        "_audio_peak": 0.002,
        "_foreground_blocked": None,
    }
    mocks = {name: Mock(return_value=value) for name, value in results.items()}
    for name, probe in mocks.items():
        monkeypatch.setattr(wx_desktop, name, probe)
    return mocks


@pytest.mark.parametrize("name,blocked,reason,error", [
    ("_notification_blocked", "screen_locked", "screen_locked", "notification_check_error"),
    ("_keyboard_idle", False, "input_active", "input_check_error"),
    ("_display_required", True, "display_required", "power_check_error"),
    ("_gamepad_active", True, "gamepad_active", "gamepad_check_error"),
    ("_audio_peak", 0.003, "audio_playing", "audio_check_error"),
    ("_foreground_blocked", "foreground_busy", "foreground_busy", "foreground_check_error"),
])
@pytest.mark.parametrize("check_errors", [False, True])
def test_each_desktop_idle_gate_fails_closed(probes, name, blocked, reason, error, check_errors):
    probes[name].return_value = blocked
    if check_errors:
        probes[name].side_effect = OSError("unavailable")
    assert wx_desktop.pc_is_truly_idle(120, 42) == (False, error if check_errors else reason)
    for later in list(probes)[list(probes).index(name) + 1:]:
        probes[later].assert_not_called()


def test_desktop_idle_requires_all_six_probes(probes):
    assert wx_desktop.pc_is_truly_idle(120, 42) == (True, "idle")
    probes["_keyboard_idle"].assert_called_once_with(120)
    probes["_foreground_blocked"].assert_called_once_with(42)


@pytest.mark.parametrize("idle", [False, True])
def test_delivery_plan_keeps_text_and_gates_images_in_order(idle):
    text = {"type": "text", "data": {"text": "hello"}}
    image = {"type": "image", "data": {"file": "base64://AAAA"}}
    assert delivery_plan([text, image], idle, "input_active") == ([text, image] if idle else [text])


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [False, True])
async def test_bridge_idle_gate_reports_requested_image_deferral(probes, monkeypatch, requested):
    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    probes["_notification_blocked"].return_value = "screen_locked"
    deliver = AsyncMock()
    monkeypatch.setattr(bridge, "deliver_images", deliver)
    text = {"type": "text", "data": {"text": "hello"}}
    image = {"type": "image", "data": {"file": "base64://AAAA", "dsh_requested_image": requested,
                                        "dsh_requested_image_turn": "turn"}}
    request = send_request(bridge, GROUP, [text, image])
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == 0
    assert receipt["data"].get("dsh_requested_image_deferred") == ("screen_locked" if requested else None)
    sent = [call.args[2] for call in bridge.sender.send.await_args_list]
    assert sent[0] == "hello"
    assert len(sent) == 1 + requested
    assert len(bridge.sends) == len(sent)
    deliver.assert_not_awaited()
    if requested:
        repeated = await bridge.send_action(request)
        assert repeated["data"]["dsh_requested_image_deferred"] == "screen_locked"
        assert bridge.sender.send.await_count == 3
