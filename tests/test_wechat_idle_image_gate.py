import time
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw

import wx_desktop
from onebot_protocol import delivery_plan
from .bridge_fixtures import peer_key, send_request
from . import test_wechat_bridge as bridge_tests
from .test_wechat_bridge import GROUP, OWNER


@pytest.fixture
def probes(monkeypatch):
    results = {
        "_notification_blocked": None,
        "_keyboard_idle": True,
        "_display_required": False,
        "_gamepad_active": False,
        "_audio_peak": 0.015,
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
    ("_audio_peak", 0.016, "audio_playing", "audio_check_error"),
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
    assert receipt["retcode"] == 0 and receipt["data"]["wx_partial_delivery"]
    assert receipt["data"].get("dsh_requested_image_deferred") == ("screen_locked" if requested else None)
    sent = [call.args[2] for call in bridge.sender.send.await_args_list]
    assert sent[0] == "hello"
    assert len(sent) == 1 + requested
    assert len(bridge.sends) == 1
    deliver.assert_not_awaited()
    if requested:
        repeated = await bridge.send_action(request)
        assert repeated["data"]["dsh_requested_image_deferred"] == "screen_locked"
        assert bridge.sender.send.await_count == 3


def test_native_voice_pcm_duration_limits():
    from io import BytesIO
    import wave
    from wx_voice import VoiceGateDeferred, load_voice_pcm

    def pcm(seconds):
        out = BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x01\x00" * int(seconds * 24000))
        return out.getvalue()

    data, duration = load_voice_pcm(pcm(0.25), {})
    assert duration == 1.2
    assert len(data) == 57600
    assert data[-2:] == b"\0\0"
    with pytest.raises(VoiceGateDeferred, match="voice_too_long"):
        load_voice_pcm(pcm(55.1), {})


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sent", "deferred", "unknown", "no_new_outbound_voice",
                                     "voice_duration_short", "db_read_error", "voice_row_unresolved"])
async def test_group_record_is_serialized_without_sending_an_at_bubble(monkeypatch, outcome, caplog, tmp_path):
    caplog.set_level("INFO")
    from wx_voice import VoiceGateDeferred

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()

    async def deliver(*args):
        assert bridge.send_lock.locked()
        if outcome == "deferred":
            raise VoiceGateDeferred("voice_interrupted")
        if outcome == "sent":
            return
        if outcome != "unknown":
            from contextlib import closing, nullcontext
            import sqlite3
            from types import SimpleNamespace

            name = "message/message_0.db"
            reader = SimpleNamespace(root=tmp_path, shards=lambda: [name], keys={name: None})
            baseline = {name: (((1, 1), None), 0)}
            monkeypatch.setattr(wx_desktop, "fingerprint", lambda _: (2, 2))
            monkeypatch.setattr(wx_desktop, "monotonic", Mock(side_effect=[0, 0, 3.1, 4.6]))
            monkeypatch.setattr(wx_desktop, "sleep", Mock())
            with closing(sqlite3.connect(":memory:")) as db:
                table = wx_desktop.message_table(GROUP)
                db.executescript(f"""CREATE TABLE {table} (local_id, local_type, real_sender_id, message_content, compress_content);
                    CREATE TABLE Name2Id (user_name);
                    INSERT INTO Name2Id VALUES('private-sender');""")
                if outcome == "voice_duration_short":
                    db.execute(f"""INSERT INTO {table} VALUES(1,34,1,'<voicemsg voicelength="1100"/>',NULL)""")
                if outcome == "voice_row_unresolved":
                    db.execute(f"INSERT INTO {table} VALUES(1,34,1,'<voicemsg/>',NULL)")
                if outcome == "db_read_error":
                    db.close()
                monkeypatch.setattr(wx_desktop, "snapshot", lambda *_: nullcontext(db))
                assert wx_desktop._wait_for_voice_row(reader, GROUP, "private-sender", baseline, 4240) is not True
            assert any(r.levelname == "INFO" and f"voice_confirm reason={outcome}" in r.getMessage()
                       for r in caplog.records)
            assert "private-sender" not in caplog.text and GROUP not in caplog.text
            if outcome == "voice_duration_short":
                assert "actual_ms=1100 minimum_ms=4240" in caplog.text
            if outcome == "db_read_error":
                assert "error_type=ProgrammingError" in caplog.text
        raise RuntimeError("voice send outcome unknown")

    native = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(bridge, "deliver_voice", native)
    request = send_request(bridge, GROUP, [
        {"type": "text", "data": {"text": ""}},
        {"type": "at", "data": {"qq": "4601"}},
        {"type": "record", "data": {"file": "base64://YQ=="}},
    ])
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == (0 if outcome == "sent" else 1500)
    assert (receipt["data"] or {}).get("wx_voice_deferred") == ("voice_interrupted" if outcome == "deferred" else None)
    native.assert_awaited_once()
    bridge.sender.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining, starts", [(35, False), (36, True)])
async def test_bridge_preserves_full_voice_worker_budget(monkeypatch, remaining, starts):
    import bridge as bridge_module
    from wx_voice import VoiceGateDeferred

    class Sender:
        media_idle_sec = 30
        last = {}
        pace = AsyncMock()
        send_voice_with_recovery = Mock()
        run_worker = AsyncMock(return_value=True)
        record_send_result = Mock()

        def worker_busy(self):
            return False

    monkeypatch.setattr(bridge_module, "Sender", Sender)
    monkeypatch.setattr(bridge_module, "monotonic", lambda: 100)
    monkeypatch.setattr(bridge_module, "load_voice_pcm", lambda *_, **__: (b"pcm", 18.0))
    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.sender = Sender()
    monkeypatch.setattr(bridge, "group_title", lambda _: "test window")
    if starts:
        await bridge.deliver_voice(GROUP, b"wav", 100 + remaining, lambda: True)
        bridge.sender.run_worker.assert_awaited_once()
        assert bridge.sender.run_worker.await_args.args[-1] == 110
        assert bridge.sender.run_worker.await_args.kwargs["timeout"] == 36
    else:
        with pytest.raises(VoiceGateDeferred, match="voice_window_expiring"):
            await bridge.deliver_voice(GROUP, b"wav", 100 + remaining, lambda: True)
        bridge.sender.run_worker.assert_not_awaited()


def voice_frames():
    before = Image.new("RGB", (595, 551), (30, 30, 31))
    draw = ImageDraw.Draw(before)
    draw.rounded_rectangle((128, 382, 522, 418), radius=8, fill=(53, 210, 141))
    draw.rounded_rectangle((135, 431, 522, 468), radius=8, fill=(53, 210, 141))
    recording = before.copy()
    ImageDraw.Draw(recording).rounded_rectangle((163, 472, 480, 523), radius=24, fill=(7, 193, 96))
    return before, recording


def test_voice_capsule_requires_new_green_pixels_after_keydown():
    before, recording = voice_frames()

    assert wx_desktop._recording_capsule(before, before.copy(), 96) is None
    assert wx_desktop._recording_capsule(before, recording, 96) is not None


def test_voice_capsule_rejects_history_bubble_scrolled_up_26px():
    before, _ = voice_frames()
    after = before.copy()
    ImageDraw.Draw(before).rectangle((245, 459, 465, 508), fill=(149, 236, 105))
    ImageDraw.Draw(after).rectangle((245, 433, 465, 482), fill=(149, 236, 105))

    assert wx_desktop._recording_capsule(before, after, 96) is None


def test_cancel_requires_restoration_of_recording_area():
    before, recording = voice_frames()
    changed = before.copy()
    ImageDraw.Draw(changed).rectangle((160, 465, 465, 530), fill=(195, 195, 195))

    assert not wx_desktop._voice_frame_restored(before, recording, 96)
    assert not wx_desktop._voice_frame_restored(before, changed, 96)
    assert wx_desktop._voice_frame_restored(before, before.copy(), 96)


def test_voice_capture_discards_a_transient_blank_printwindow_frame(monkeypatch):
    before, _ = voice_frames()
    blank = Image.new("RGB", before.size)
    captured = iter([blank, before])
    monkeypatch.setattr(wx_desktop, "_capture_voice_frame", lambda _: next(captured))

    assert wx_desktop._voice_frame(42) is before


def test_voice_input_stamp_never_uses_sendinput_tick(monkeypatch):
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", None)
    delegate = Mock(return_value=(123, True))
    monkeypatch.setattr(wx_desktop, "_raw_input_tick", delegate)
    assert wx_desktop.human_input_stamp(monitored=True) is None
    delegate.assert_not_called()
    assert wx_desktop.human_input_stamp() == 123


def test_tagged_raw_keyboard_packet_cannot_hide_a_real_key(monkeypatch, tmp_path):
    monkeypatch.setattr(wx_desktop, "DATA", tmp_path)
    monitor = wx_desktop._InputMonitor()
    human = Mock()
    monkeypatch.setattr(monitor, "_mark_human", human)
    monkeypatch.setattr(wx_desktop, "observe_foreground", Mock())

    def packet(mark):
        key = wx_desktop.RAWKEYBOARD(VKey=0xA5, ExtraInformation=mark)
        size = wx_desktop.c.sizeof(wx_desktop.RAWINPUTHEADER) + wx_desktop.c.sizeof(key)
        return bytes(wx_desktop.RAWINPUTHEADER(dwType=1, dwSize=size, hDevice=1)) + bytes(key)

    monitor._raw_packet(packet(wx_desktop._SEND_INPUT_MARK), sniffing=False)
    human.assert_not_called()
    monitor._raw_packet(packet(0), sniffing=False)
    human.assert_called_once()

    def send_input(count, events, _):
        assert events[0].data.keyboard.extra == wx_desktop._SEND_INPUT_MARK
        return count

    monkeypatch.setattr(wx_desktop.user32, "SendInput", send_input)
    assert wx_desktop._send_keys([(0xA5, 1), (0xA5, 3)], [])


@pytest.mark.parametrize("scenario", ["slow_focus", "post_input", "post_switch", "post_pad_error", "complete", "retry_up", "unknown_up", "interrupted", "unobserved", "capture_lost", "no_frame", "expired", "late_gate", "before_focus"])
def test_voice_requires_recording_evidence_and_holds_until_full_pcm(monkeypatch, scenario):
    from types import SimpleNamespace
    from wx_voice import VoiceDevice, VoiceGateDeferred

    clock, held, stamp = 100.0, [], [1]
    releases = []
    restored = []
    foreground = [20]
    monkeypatch.setattr(wx_desktop, "_restore_window", lambda *_: restored.append(clock))
    capturing = [scenario != "unobserved"]
    desktop = SimpleNamespace(GetForegroundWindow=lambda: foreground[0], GetWindow=lambda *_: 0,
                              GetDpiForWindow=lambda _: 96, GetAsyncKeyState=lambda _: 0,
                              PostMessageW=Mock(return_value=True))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    for name, value in {
        "_keyboard_idle": True, "window_matches": True, "_activate_window": True,
        "_desktop_locked": False, "_notification_blocked": False, "_foreground_blocked": None,
        "_display_required": False, "_gamepad_packets": {}, "_wait_for_voice_row": True, "_voice_db_state": True,
    }.items():
        monkeypatch.setattr(wx_desktop, name, Mock(return_value=value))
    edit = SimpleNamespace(IsEnabled=True, IsOffscreen=False, HasKeyboardFocus=True, SetFocus=lambda: True,
                           GetValuePattern=lambda: SimpleNamespace(IsReadOnly=False, Value=""))
    before, _ = voice_frames()
    monkeypatch.setattr(wx_desktop, "controls", lambda _: ([edit], []))
    monkeypatch.setattr(wx_desktop, "human_input_stamp", lambda **_: stamp[0])
    frame = Mock(side_effect=OSError("capture timed out")) if scenario == "no_frame" else Mock(return_value=before)
    monkeypatch.setattr(wx_desktop, "_voice_frame", frame)
    monkeypatch.setattr(wx_desktop, "_voice_capture_manager", lambda _: object(), raising=False)
    monkeypatch.setattr(wx_desktop, "_voice_capture_active", lambda *_: bool(held) and capturing[0], raising=False)
    monkeypatch.setattr(wx_desktop, "monotonic", lambda: clock)

    def sleep(seconds):
        nonlocal clock
        clock += seconds
        if releases and scenario == "post_input":
            stamp[0] += 1
        if releases and scenario == "post_switch":
            foreground[0] = 30

    def activate(*_):
        foreground[0] = 10
        if scenario == "slow_focus":
            sleep(0.3)
        return True

    monkeypatch.setattr(wx_desktop, "_activate_window", activate)

    def keys(events, pressed):
        if events[0][1] & 2:
            releases.append(clock)
            if scenario == "post_pad_error":
                wx_desktop._gamepad_packets.side_effect = OSError("pad unavailable")
            if scenario == "unknown_up":
                held.clear()  # Simulate a delivered key-up with an indeterminate API result.
                raise OSError("unknown key-up result")
            if scenario == "retry_up" and len(releases) == 1:
                raise OSError("temporary key-up failure")
            expected_hold = {"complete": 118.45, "retry_up": 118.45, "no_frame": 118.45, "interrupted": 101,
                             "unobserved": 101.2, "capture_lost": 101, "late_gate": 101}
            assert clock >= expected_hold.get(scenario, 118.45)
            pressed.clear()
        else:
            if scenario == "slow_focus":
                assert clock >= 100.5
            elif scenario == "complete":
                assert clock < 100.2
            pressed.append(events[0][0])
        held[:] = pressed
        return True

    pcm = b"\x00\x01\x00\x01" * (48000 * 18)

    def play(_, payload, active):
        assert held and payload is pcm and active()
        checks = wx_desktop._display_required.call_count
        for _ in range(19):
            sleep(0.01)
            assert active()
        assert wx_desktop._display_required.call_count == checks
        sleep(0.81)
        if scenario == "late_gate":
            raise VoiceGateDeferred("input_active")
        if scenario == "interrupted":
            stamp[0] += 1
            assert not active()
            assert not held  # No driver cleanup while Right Alt is still down.
            return False
        if scenario == "capture_lost":
            capturing[0] = False
            assert not active()
            assert not held  # No driver cleanup while Right Alt is still down.
            return False
        sleep(17)
        return active()

    monkeypatch.setattr(wx_desktop, "sleep", sleep)
    monkeypatch.setattr(wx_desktop, "_send_keys", keys)
    monkeypatch.setattr(wx_desktop, "play_voice_pcm", Mock(side_effect=play))
    args = (None, GROUP, "example", 10, object(), True, 11, "test window",
            VoiceDevice(1, "render endpoint", capture_endpoint="capture endpoint"), pcm, None, 30, lambda: True)
    if scenario == "before_focus":
        edit.SetFocus = Mock(return_value=True)

        def takeover(_):
            stamp[0] += 1
            return [edit], []

        monkeypatch.setattr(wx_desktop, "controls", takeover)
        with pytest.raises(VoiceGateDeferred, match="input_active"):
            wx_desktop._record_voice(*args)
        edit.SetFocus.assert_not_called()
    elif scenario in {"complete", "no_frame", "retry_up", "slow_focus", "post_input", "post_switch", "post_pad_error"}:
        assert wx_desktop._record_voice(*args) is True
        desktop.PostMessageW.assert_not_called()
        wx_desktop._wait_for_voice_row.assert_called_once()
        assert wx_desktop._wait_for_voice_row.call_args.args[-1] == 12600
        assert len(releases) == (2 if scenario == "retry_up" else 1)
        if scenario.startswith("post_"):
            assert not restored and clock - releases[-1] < 0.1
        else:
            assert len(restored) == 1 and 0.45 <= restored[0] - releases[-1] < 0.49
    elif scenario == "unknown_up":
        assert wx_desktop._record_voice(*args) is True
        assert len(releases) == 3
        desktop.PostMessageW.assert_not_called()
        wx_desktop._wait_for_voice_row.assert_not_called()
        wx_desktop._voice_db_state.assert_called_once_with(None, GROUP, "example", None, minimum_ms=12600)
    elif scenario == "expired":
        with pytest.raises(VoiceGateDeferred, match="voice_window_expiring") as caught:
            wx_desktop._record_voice(*args, latest_start=100.02)
        assert caught.value.allow_text_fallback
        desktop.PostMessageW.assert_not_called()
        wx_desktop._wait_for_voice_row.assert_not_called()
    else:
        with pytest.raises(VoiceGateDeferred, match="voice_cancel_unconfirmed") as caught:
            wx_desktop._record_voice(*args)
        assert not caught.value.allow_text_fallback
        desktop.PostMessageW.assert_called()
        wx_desktop._wait_for_voice_row.assert_not_called()
    assert wx_desktop.play_voice_pcm.call_count == (0 if scenario in {"unobserved", "expired", "before_focus"} else 1)
    assert not held


@pytest.mark.parametrize("confirmation, cancel_post, intervention, reason", [
    (False, True, None, "voice_interrupted"),
    (True, True, None, "voice_cancel_unconfirmed"),
    (None, True, None, "voice_cancel_unconfirmed"),
    (False, False, None, "voice_cancel_unconfirmed"),
    (False, True, "stamp", "input_active"),
    (False, True, "foreground", "input_active"),
    (False, True, "key", "input_active"),
    (False, True, "changing_baseline", "voice_interrupted"),
    (False, True, "capsule_stays", "voice_cancel_unconfirmed"),
    (False, True, "capsule_returns", "voice_cancel_unconfirmed"),
])
def test_voice_gate_checks_input_after_capture_and_requires_cancel_evidence(
        monkeypatch, confirmation, cancel_post, intervention, reason):
    from types import SimpleNamespace
    from wx_voice import VoiceGateDeferred

    calls = []
    permit = [True]
    desktop = SimpleNamespace(GetForegroundWindow=Mock(return_value=10), GetWindow=lambda *_: 0,
                              GetDpiForWindow=lambda _: 96,
                              GetAsyncKeyState=Mock(return_value=0), PostMessageW=Mock(return_value=cancel_post))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    for key, value in {
        "human_input_stamp": 1, "_keyboard_idle": True, "window_matches": True,
        "_activate_window": True, "_desktop_locked": False, "_notification_blocked": False,
        "_foreground_blocked": None, "_display_required": False, "_gamepad_packets": {},
        "_wait_for_voice_row": None, "_voice_db_state": confirmation, "_post_click": None, "sleep": None,
    }.items():
        monkeypatch.setattr(wx_desktop, key, Mock(return_value=value))
    edit = SimpleNamespace(IsEnabled=True, IsOffscreen=False, HasKeyboardFocus=True, SetFocus=lambda: True,
                           GetValuePattern=lambda: SimpleNamespace(IsReadOnly=False, Value=""))
    monkeypatch.setattr(wx_desktop, "controls", lambda _: ([edit], []))
    before, recording = voice_frames()
    rest = [recording] * 4 if intervention == "capsule_stays" else [before, before]
    if intervention == "capsule_returns":
        rest += [recording] * 4
    else:
        rest += [before, before]
    frames = iter([before, recording if intervention == "changing_baseline" else before, recording, *rest])

    def capture(_):
        if desktop.PostMessageW.called:
            assert calls[-1] == (0xA5, 3)
        if intervention == "stamp":
            wx_desktop.human_input_stamp.return_value = 2
        elif intervention == "foreground":
            desktop.GetForegroundWindow.return_value = 20
        elif intervention == "key":
            desktop.GetAsyncKeyState.return_value = 0x8000
        return next(frames)

    monkeypatch.setattr(wx_desktop, "_voice_frame", capture)

    def keys(events, pressed):
        calls.extend(events)
        if events[0][1] & 2:
            pressed.clear()
        else:
            pressed.append(events[0][0])
        return True

    monkeypatch.setattr(wx_desktop, "_send_keys", keys)

    def no_wait_while_cancelling(_):
        if desktop.PostMessageW.called:
            assert calls[-1] == (0xA5, 3)

    wx_desktop.sleep.side_effect = no_wait_while_cancelling

    def interrupted_play(_device, _pcm, allowed):
        permit[0] = False
        assert not allowed()
        return False

    monkeypatch.setattr(wx_desktop, "play_voice_pcm", interrupted_play)
    with pytest.raises(VoiceGateDeferred, match=reason) as caught:
        wx_desktop._record_voice(None, GROUP, "example", 10, object(), True, 11, "test window",
                                 None, b"", None, 30, lambda: permit[0])
    assert caught.value.allow_text_fallback is (not calls)
    wx_desktop._wait_for_voice_row.assert_not_called()
    assert wx_desktop._voice_db_state.call_count == int(bool(calls) and cancel_post and intervention is None)
    if intervention in {"stamp", "foreground", "key", "changing_baseline"}:
        assert not calls
        desktop.PostMessageW.assert_not_called()
    else:
        assert calls == [(0xA5, 1), (0xA5, 3)]
        assert [post.args[:3] for post in desktop.PostMessageW.call_args_list] == [
            (10, 0x0100, 0x1B), (10, 0x0101, 0x1B)]


@pytest.mark.parametrize("failure, compatible_releases, bitmap_releases", [
    ("source", 0, 0),
    ("capture", 0, 0),
    ("bitmap", 1, 0),
    ("print", 1, 1),
    ("delete", 1, 1),
    ("bitmap_delete", 1, 1),
])
def test_voice_capture_releases_acquired_gdi_resources(monkeypatch, failure, compatible_releases, bitmap_releases):
    import sys

    gui, ui, desktop = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32ui", ui)
    monkeypatch.setattr(wx_desktop, "user32", desktop)

    def client_rect(_, rect):
        rect._obj.right = 300
        rect._obj.bottom = 250
        return True

    desktop.GetClientRect.side_effect = client_rect
    desktop.PrintWindow.return_value = False
    gui.GetDC.return_value = 10
    source = ui.CreateDCFromHandle.return_value
    capture = source.CreateCompatibleDC.return_value
    bitmap = ui.CreateBitmap.return_value
    bitmap.GetHandle.return_value = 0 if failure == "bitmap" else 20
    if failure != "print":
        methods = {"source": ui.CreateDCFromHandle, "capture": source.CreateCompatibleDC,
                   "bitmap": bitmap.CreateCompatibleBitmap, "delete": capture.DeleteDC,
                   "bitmap_delete": gui.DeleteObject}
        methods[failure].side_effect = OSError("fixture GDI failure")

    with pytest.raises(OSError):
        wx_desktop._capture_voice_frame(42)
    gui.ReleaseDC.assert_called_once_with(42, 10)
    assert capture.DeleteDC.call_count == compatible_releases
    assert gui.DeleteObject.call_count == bitmap_releases


def test_virtual_mic_status_caches_by_pids_and_device_hints(monkeypatch):
    import wx_voice

    now = [100.0]
    monkeypatch.setattr(wx_voice, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_voice, "_virtual_mic_cache", {})
    probe = Mock(return_value=(None, "virtual_mic_unbound"))
    monkeypatch.setattr(wx_voice, "voice_device", probe)
    config = {"voice_output_device": "example device"}

    assert wx_voice.virtual_mic_status((8, 3), config) == (False, "virtual_mic_unbound")
    probe.return_value = (object(), "idle")
    now[0] += 9.9
    assert wx_voice.virtual_mic_status((3, 8), config) == (False, "virtual_mic_unbound")
    assert probe.call_count == 1
    now[0] += 0.1
    assert wx_voice.virtual_mic_status((3, 8), config) == (True, "idle")
    assert wx_voice.virtual_mic_status((3, 8), config, force_refresh=True) == (True, "idle")
    assert wx_voice.virtual_mic_status((3,), config) == (True, "idle")
    assert wx_voice.virtual_mic_status((3,), {"voice_input_device": "other"}) == (True, "idle")
    assert probe.call_count == 5


@pytest.mark.parametrize("outcome", ["returned", "unreturned", "close_failed"])
def test_winmm_retries_and_keeps_unreturned_buffers_alive(monkeypatch, caplog, outcome):
    import wx_voice

    winmm = Mock()
    monkeypatch.setattr(wx_voice.c.windll, "winmm", winmm)
    monkeypatch.setattr(wx_voice, "_wave_endpoint", lambda *_: "example-device")
    monkeypatch.setattr(wx_voice, "_wave_residuals", [])
    sleep = Mock()
    monkeypatch.setattr(wx_voice, "sleep", sleep)
    play = [True]

    def write(*_):
        play[0] = False
        return 0

    winmm.waveOutOpen.return_value = winmm.waveOutPrepareHeader.return_value = 0
    winmm.waveOutWrite.side_effect = write
    winmm.waveOutReset.return_value = 1
    winmm.waveOutClose.return_value = 1 if outcome == "close_failed" else 0
    if outcome == "unreturned":
        winmm.waveOutUnprepareHeader.return_value = 33
    else:
        winmm.waveOutUnprepareHeader.side_effect = [33, 0]

    device = wx_voice.VoiceDevice(1, "example-device")
    assert wx_voice.play_voice_pcm(device, b"\x01\x00", lambda: play[0]) is False
    winmm.waveOutReset.assert_called_once()
    assert winmm.waveOutClose.call_count == (0 if outcome == "unreturned" else 1)
    assert winmm.waveOutUnprepareHeader.call_count == (11 if outcome == "unreturned" else 2)
    assert sleep.call_count == (10 if outcome == "unreturned" else 1)
    assert len(wx_voice._wave_residuals) == (0 if outcome == "returned" else 1)
    assert "waveOutReset" in caplog.text
    if outcome == "unreturned":
        _, [(buffer, header)] = wx_voice._wave_residuals[0]
        assert header.data == wx_voice.c.addressof(buffer)
        assert header.size == device.rate * device.channels * 2 // 10
        assert "waveOutUnprepareHeader" in caplog.text
        with pytest.raises(OSError, match="cleanup pending"):
            wx_voice.play_voice_pcm(device, b"\x01\x00", lambda: True)
        winmm.waveOutOpen.assert_called_once()
    if outcome == "close_failed":
        assert not wx_voice._wave_residuals[0][1]
        assert "waveOutClose" in caplog.text
    if outcome != "returned":
        winmm.waveOutReset.return_value = winmm.waveOutClose.return_value = 0
        winmm.waveOutUnprepareHeader.side_effect = None
        winmm.waveOutUnprepareHeader.return_value = 0
        assert wx_voice.play_voice_pcm(device, b"", lambda: True) is True
        assert not wx_voice._wave_residuals


def test_winmm_removes_invalidated_output_handle(monkeypatch):
    import wx_voice

    winmm = Mock()
    winmm.waveOutReset.return_value = 5  # MMSYSERR_INVALHANDLE
    winmm.waveOutClose.return_value = 5
    winmm.waveOutUnprepareHeader.return_value = 5
    monkeypatch.setattr(wx_voice.c.windll, "winmm", winmm)
    block = wx_voice.c.create_string_buffer(b"\x00\x00")
    header = wx_voice._WaveHeader(wx_voice.c.addressof(block), 2)
    monkeypatch.setattr(wx_voice, "_wave_residuals", [(wx_voice.c.c_void_p(99), [(block, header)])])
    assert wx_voice.play_voice_pcm(wx_voice.VoiceDevice(1, "example-device"), b"", lambda: True) is True
    assert not wx_voice._wave_residuals


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sent", "deferred", "unknown", "text_failed", "paired",
                                     "paired_unknown", "cancel_unconfirmed", "paired_cancel_unconfirmed"])
async def test_stella_wire_falls_back_only_before_voice_send(tmp_path, monkeypatch, outcome):
    import base64
    import wave

    from wx_voice import VoiceGateDeferred

    wav_path = tmp_path / "fixture-example1.wav"
    with wave.open(str(wav_path), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 24)
    raw = wav_path.read_bytes()

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    bridge.reader.display_name = Mock(return_value="Example")
    bridge.sender.send.return_value = outcome != "text_failed"
    if outcome in ("deferred", "text_failed", "paired"):
        error = VoiceGateDeferred("voice_interrupted")
    elif outcome.endswith("cancel_unconfirmed"):
        error = VoiceGateDeferred("voice_cancel_unconfirmed", allow_text_fallback=False)
    elif outcome in ("unknown", "paired_unknown"):
        error = RuntimeError("voice outcome unknown")
    else:
        error = None
    monkeypatch.setattr(bridge, "deliver_voice", AsyncMock(side_effect=error))
    voice = {"file": "base64://" + base64.b64encode(raw).decode(),
             "wx_fallback_text": "fallback https://example.com/a?pass_ticket=fixture"}
    if outcome.startswith("paired"):
        voice["wx_voice_fallback"] = False
    request = send_request(bridge, GROUP, [
        {"type": "at", "data": {"qq": str(bridge.ids.to_num("user", GROUP))}},
        {"type": "record", "data": voice},
    ])
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == (0 if outcome in ("sent", "deferred") else 1500)
    if outcome.endswith("cancel_unconfirmed"):
        assert receipt["data"] == {"wx_voice_deferred": "voice_cancel_unconfirmed"}
    if outcome in ("deferred", "text_failed"):
        assert bridge.sender.send.await_count == 1
        assert bridge.sender.send.await_args.args[2].startswith("＠Example fallback")
        assert bridge.sender.send.await_args.args[2] == "＠Example fallback https://example.com/a"
    else:
        bridge.sender.send.assert_not_awaited()
    assert list(tmp_path.iterdir()) == [wav_path]


def test_voice_cancel_database_cannot_clear_unknown_sender_in_second_shard(monkeypatch, tmp_path):
    from contextlib import closing, nullcontext
    import hashlib
    import sqlite3
    from types import SimpleNamespace

    shards = ["message/message_0.db", "message/message_1.db"]
    stamp = (1, 1, 1, 1)
    baseline = dict.fromkeys(shards, ((stamp, None), 0))
    reader = SimpleNamespace(root=tmp_path, keys=dict.fromkeys(shards), shards=lambda: shards)
    monkeypatch.setattr(wx_desktop, "fingerprint", lambda path: (
        None if path.name.endswith("-wal") else (2, 2, 1, 1) if path.name == "message_1.db" else stamp))
    with closing(sqlite3.connect(":memory:")) as db:
        table = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()
        db.executescript(f"""CREATE TABLE {table} (local_id, local_type, real_sender_id, message_content, compress_content);
            CREATE TABLE Name2Id (user_name);
            INSERT INTO {table} VALUES(1, 34, 9, '<msg><voicemsg voicelength="1100"/></msg>', NULL);""")
        monkeypatch.setattr(wx_desktop, "snapshot", lambda *_: nullcontext(db))
        checked = {}
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked) is None
        assert shards[1] not in checked
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(9, 'fixture-self')")
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked) is True
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked, 4240) is None
        db.execute(f"UPDATE {table} SET message_content=?", ('<msg><voicemsg voicelength="4600"/></msg>',))
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked, 4240) is True


@pytest.mark.asyncio
async def test_selfcheck_reuses_shard_results_and_refreshes_virtual_mic(monkeypatch, tmp_path):
    import dashboard_data
    import wx_sender
    import wx_voice

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.reader.root = tmp_path
    (tmp_path / "message").mkdir()
    (tmp_path / "message/message_2.db").touch()
    bridge.reader.names = {OWNER: "Owner", GROUP: "Room"}
    keys = {name: "key" for name in dashboard_data.SHARDS}
    bridge.reader.refresh_keys = Mock(return_value=keys)
    probe = Mock(side_effect=lambda path, key: {"readable": True, "matched": bool(key)})
    microphone = Mock(return_value=(False, "virtual_mic_unbound"))
    monkeypatch.setattr(dashboard_data, "probe_shard", probe)
    monkeypatch.setattr(dashboard_data, "codec_ready", lambda: True)
    monkeypatch.setattr(wx_sender, "account_pids", lambda root: ({10}, {10, 11}))
    monkeypatch.setattr(wx_sender, "status_windows", lambda *a, **kw: (True, {"Owner": [True]}))
    monkeypatch.setattr(wx_voice, "virtual_mic_status", microphone)
    result = await bridge.dashboard_selfcheck()
    assert result["database"]["state"] == "error" and result["window"]["state"] == "error"
    assert result["shards"]["message_2.db"]["code"] == "key_missing"
    assert {w["code"] for w in result["windows"]} == {"window_open", "window_missing"}
    assert result["virtual_mic"]["state"] == "warn" and "未绑定" in result["virtual_mic"]["advice"]
    assert result["ws"]["state"] == "error" and result["ffmpeg"]["state"] == "ok"
    assert all({"state", "code", "advice", "checked_at"} <= item.keys() for item in
               [*result["windows"], *result["shards"].values(), result["weixin"], result["ws"]])
    bridge.reader.refresh_keys.assert_called_once()
    assert probe.call_count == 4
    microphone.assert_called_once_with({10, 11}, bridge.c, force_refresh=True)
    bridge.sender.send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [GROUP, OWNER])
@pytest.mark.parametrize(("windows", "expected"), [([(7, True)], "idle"), ([(7, False)], "idle"),
                                                  ([(8, True)], "window_missing"),
                                                  ([(7, True), (7, True)], "window_missing"),
                                                  ([], "window_missing")])
async def test_voice_preflight_uses_native_window_probe(monkeypatch, tmp_path, chat, windows, expected):
    from types import SimpleNamespace

    import bridge as bridge_module
    import wx_sender
    from aiohttp import WSMsgType
    from wx_sender import Sender

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    title = "Fixture chat"
    bridge.reader.names[chat] = title
    message_dir = tmp_path / "message"
    message_dir.mkdir()
    (message_dir / "message_0.db").touch()
    bridge.sender = Mock(spec=Sender, pending=None, worker_busy=Mock(return_value=False), media_idle_sec=30, root=tmp_path)
    bridge.respond = AsyncMock()
    monkeypatch.setattr(bridge_module, "account_pids", lambda _: ({7}, {7, 8}))
    voice_gate = Mock(return_value=(True, "idle"))
    monkeypatch.setattr(wx_desktop, "status_voice", voice_gate)

    monkeypatch.setattr(wx_desktop, "_target", Mock(side_effect=AssertionError("unexpected UIA call")))
    probe = Mock(return_value=[(hwnd, pid, title, visible)
                               for hwnd, (pid, visible) in enumerate(windows, start=99)])
    monkeypatch.setattr(wx_sender, "_native_chat_windows", probe)

    async def frames():
        kind, numeric_id = peer_key(bridge, chat)
        param = "group_id" if kind == "group" else "user_id"
        yield SimpleNamespace(type=WSMsgType.TEXT, json=lambda: {
            "action": "get_status", "params": {param: numeric_id}, "echo": "fixture",
        })

    await bridge.receive(frames(), None)
    assert bridge.respond.await_args.args[3] == {
        "online": True, "good": False, "db_ok": False, "receive_interrupted": True, "missing_key_count": None,
        "wx_voice_ready": expected == "idle", "wx_voice_gate_reason": expected,
    }
    wx_desktop._target.assert_not_called()
    probe.assert_called_once_with({7, 8}, {title}, chat_class=True)
    if expected == "idle":
        voice_gate.assert_called_once_with(30, {7}, bridge.c)
    else:
        voice_gate.assert_not_called()


@pytest.mark.parametrize("failure", ["waveOutReset", "waveOutUnprepareHeader", "waveOutClose", None])
def test_winmm_ring_cleanup_after_driver_exception(monkeypatch, failure):
    import wx_voice as voice

    driver = Mock()
    for name in ("Open", "PrepareHeader", "UnprepareHeader", "Reset", "Close"):
        getattr(driver, "waveOut" + name).return_value = 0
    monkeypatch.setattr(voice.c.windll, "winmm", driver)
    monkeypatch.setattr(voice, "_wave_endpoint", lambda *_: "test-device")
    monkeypatch.setattr(voice, "_wave_residuals", [])
    blocks = []
    device = voice.VoiceDevice(1, "test-device", 100, 1)
    pcm = bytes(range(113)) + b"\x00"

    def write(_, pointer, size):
        h = pointer._obj
        blocks.append(voice.c.string_at(h.data, h.size))
        assert driver.waveOutPrepareHeader.call_count - driver.waveOutUnprepareHeader.call_count <= 3
        h.flags = 1
        return 0

    driver.waveOutWrite.side_effect = write
    if failure:
        # Fail in final cleanup, after older buffers have already been returned.
        driver.waveOutReset.side_effect = lambda _: setattr(getattr(driver, failure), "side_effect", OSError()) or 0
        if failure == "waveOutReset":
            driver.waveOutReset.side_effect = OSError()
        with pytest.raises(OSError):
            voice.play_voice_pcm(device, pcm, lambda: True)
        _, pending = voice._wave_residuals[0]
        assert len(pending) == (0 if failure == "waveOutClose" else 3)
        assert all(header.data == voice.c.addressof(block) for block, header in pending)
        driver.waveOutReset.side_effect = getattr(driver, failure).side_effect = None
        assert voice.play_voice_pcm(device, b"", lambda: True)
    else:
        assert voice.play_voice_pcm(device, pcm, lambda: True)
    assert b"".join(blocks) == bytes(20) + pcm + bytes(20)
    assert not voice._wave_residuals


def test_voice_source_checks_decoded_byte_limit(monkeypatch):
    import wx_voice as voice

    monkeypatch.setattr(voice, "MAX_VOICE_BYTES", 1)
    assert voice.voice_source("base64://YQ==") == b"a"
    with pytest.raises(voice.VoiceGateDeferred, match="voice_too_long"):
        voice.voice_source("base64://YWJj")


def test_capture_thread_start_failure_does_not_block_later_capture(monkeypatch):
    from threading import Lock
    lock = Lock()
    monkeypatch.setattr(wx_desktop, "_VOICE_CAPTURE_LOCK", lock)
    monkeypatch.setattr(wx_desktop, "_voice_capture_thread", None)
    monkeypatch.setattr(wx_desktop, "Thread", Mock(side_effect=OSError()))
    with pytest.raises(OSError):
        wx_desktop._voice_frame(123)
    assert not lock.locked()


def test_core_audio_released_before_uninitializing_on_failure(monkeypatch):
    events = []

    class Device:
        @staticmethod
        def Activate(*args):
            raise OSError()

        def __del__(self):
            events.append("device")

    class Enumerator:
        @staticmethod
        def GetDefaultAudioEndpoint(*args):
            return Device()

        def __del__(self):
            events.append("enumerator")

    monkeypatch.setattr(wx_desktop, "CoCreateInstance", lambda *a, **k: Enumerator())
    monkeypatch.setattr(wx_desktop, "CoInitializeEx", lambda: events.append("init"))
    monkeypatch.setattr(wx_desktop, "CoUninitialize", lambda: events.append("uninit"))
    with pytest.raises(OSError):
        wx_desktop._audio_peak()
    assert sorted(events[1:-1]) == ["device", "enumerator"]
    assert events[-1] == "uninit"


@pytest.mark.parametrize("windows", [[(7, True), (7, False)], [(8, True)]])
def test_voice_dashboard_rejects_ambiguous_or_non_owner_window(tmp_path, monkeypatch, windows):
    import bridge as mod
    import wx_sender
    from dashboard import DashboardState

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.dashboard = DashboardState()
    bridge.dashboard.watch_until = float("inf")
    bridge.sender = wx_sender.Sender(tmp_path, 0)
    (tmp_path / "message").mkdir()
    (tmp_path / "message/message_0.db").touch()
    monkeypatch.setattr(mod, "account_pids", lambda _: ({7}, {7, 8}))
    monkeypatch.setattr(wx_sender, "_native_chat_windows",
                        lambda *a, **kw: [(i, pid, "peer", visible) for i, (pid, visible) in enumerate(windows)])
    monkeypatch.setattr(mod, "virtual_mic_status", lambda *_: (True, "idle"))
    monkeypatch.setattr(wx_desktop, "_desktop_locked", lambda: False)
    monkeypatch.setattr(wx_desktop, "status_input", lambda *a, **kw: {"can_send_media": True,
                                                                    "media_gate_reason": "idle"})
    health, _ = bridge.status_probe({"peer"}, 30)
    assert not health["can_send_voice"]
    assert health["wx_voice_gate_reason"] == "window_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["status", "media", "prepare"])
async def test_slow_probe_cannot_pile_up_after_timeout(monkeypatch, tmp_path, operation):
    import asyncio
    from threading import Event
    from types import SimpleNamespace
    from aiohttp import WSMsgType

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.respond = AsyncMock()
    started, release = Event(), Event()

    def block(*_):
        started.set()
        release.wait(3)

    async def frames():
        for _ in range(3):
            yield SimpleNamespace(type=WSMsgType.TEXT, json=lambda: {"action": "get_status"})

    probe = Mock(side_effect=block)
    try:
        with bridge_tests.timeout_after(started, budget=0.65 if operation == "status" else None):
            if operation == "prepare":
                from wx_sender import Sender
                monkeypatch.setattr("wx_media.materialize_images", probe)
                bridge.sender = Sender(tmp_path, 0)
                bridge.reader.names[GROUP] = "Fixture"
                for _ in range(3):
                    with pytest.raises(TimeoutError):
                        await bridge.deliver_images(GROUP, "fixture", time.monotonic() + 3, lambda: True)
            elif operation == "media":
                monkeypatch.setattr(wx_desktop, "check_send_idle", probe)
                image = [{"type": "image", "data": {"file": "base64://AAAA"}}]
                for _ in range(3):
                    assert await bridge._delivery_plan(GROUP, "group", image) == ([], "idle_probe_timeout")
            else:
                monkeypatch.setattr(bridge, "voice_status", probe)
                await bridge.receive(frames(), None)
                assert [c.args[3]["wx_voice_gate_reason"] for c in bridge.respond.await_args_list] == [
                    "idle_probe_timeout"] * 3
        probe.assert_called_once()
    finally:
        release.set()
        await asyncio.gather(*bridge._probes.values())
    assert not bridge._probes


@pytest.mark.asyncio
async def test_unknown_text_outcome_never_sends_deferred_image_notice(monkeypatch):
    bridge = bridge_tests.DeliveryV11Tests().bridge_for(sent=False)
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    monkeypatch.setattr(wx_desktop, "check_send_idle", lambda *_: (False, "screen_locked"))
    request = send_request(bridge, GROUP, [
        {"type": "text", "data": {"text": "one"}},
        {"type": "image", "data": {"file": "base64://AAAA", "dsh_requested_image": True}},
    ])
    reply = await bridge.send_action(request)
    assert reply["retcode"] == 1500
    bridge.sender.send.assert_awaited_once()
    assert not bridge.image_notices


def test_audio_meter_failure_is_not_mistaken_for_no_endpoint(monkeypatch):
    error = wx_desktop.COMError(-2147023728, "not found", None)
    meter = Mock()
    meter.GetPeakValue.side_effect = error
    enum = Mock()
    enum.GetDefaultAudioEndpoint.return_value.Activate.return_value.QueryInterface.return_value = meter
    monkeypatch.setattr(wx_desktop, "CoCreateInstance", lambda *a, **kw: enum)
    with pytest.raises(wx_desktop.COMError):
        wx_desktop._read_audio_peak()
    enum.GetDefaultAudioEndpoint.side_effect = error
    assert wx_desktop._read_audio_peak() == 0


@pytest.mark.parametrize("trigger", ["left", "right"])
def test_held_gamepad_trigger_is_unsigned(monkeypatch, trigger):
    def read(index, state):
        if index:
            return 1167
        setattr(state._obj.pad, trigger, 255)
        return 0

    monkeypatch.setattr(wx_desktop, "xinput", Mock(XInputGetState=read))
    assert wx_desktop._gamepad_packets() is None


def test_misaligned_endpoint_length_is_rejected_before_copy():
    import wx_voice

    def query(_, code, result, size):
        assert code == 0x0812
        result._obj.value = 3
        return 0

    assert wx_voice._wave_endpoint(Mock(waveOutMessage=query), "Out", 3) == ""


@pytest.mark.parametrize("bound", [True, False])
def test_voice_requires_target_binding_and_observes_account_family(monkeypatch, tmp_path, bound):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from wx_voice import VoiceGateDeferred
    import wx_desktop as d

    reader = SimpleNamespace(root=tmp_path)
    window = SimpleNamespace(ProcessId=7, Name="Fixture")
    monkeypatch.setattr(d.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(d, "dpi_context", lambda *_: nullcontext())
    monkeypatch.setattr(d, "_desktop_locked", lambda: False)
    monkeypatch.setattr(d, "check_send_idle", lambda *_: (True, "idle"))
    monkeypatch.setattr(d, "account_pids", lambda _: ({7}, {7: 8, 8: 0}))
    monkeypatch.setattr(d, "find_group_window", lambda *_, **kw: (1, window, True))
    monkeypatch.setattr(d, "_voice_db_state", Mock(return_value={}))
    monkeypatch.setattr(d, "_record_voice", Mock(return_value=True))
    policy = Mock(side_effect=lambda pids, _: ((object(), "idle") if bound or 8 in pids
                                               else (None, "virtual_mic_unbound")))
    monkeypatch.setattr(d, "voice_device", policy)
    args = (reader, GROUP, "Fixture", "self", b"pcm", {}, 30, 100, lambda: True)
    if bound:
        assert d.send_voice(*args)
        assert d._record_voice.call_args.kwargs["pids"] == {7, 8}
    else:
        with pytest.raises(VoiceGateDeferred, match="virtual_mic_unbound"):
            d.send_voice(*args)
        d._record_voice.assert_not_called()
    policy.assert_called_once_with({7}, {})

def test_top_down_bgrx_and_capture_worker_reuse(monkeypatch):
    import sys
    import threading

    before, recording = voice_frames()
    api, gui, ui = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32ui", ui)
    monkeypatch.setattr(wx_desktop, "user32", api)
    threads = []

    def bounds(_, rect):
        rect._obj.right, rect._obj.bottom = before.size
        threads.append(threading.current_thread())
        return True

    api.GetClientRect.side_effect = bounds
    bitmap = ui.CreateBitmap.return_value
    bitmap.GetBitmapBits.side_effect = [im.tobytes("raw", "BGRX") for im in (recording, before)]
    frame = wx_desktop._voice_frame(9)
    assert wx_desktop._recording_capsule(before, frame, 96)
    assert wx_desktop._voice_frame_restored(before, wx_desktop._voice_frame(9), 96)
    assert threads[0] is threads[1] and threads[0] is not threading.current_thread()


@pytest.mark.parametrize("second", [33, 0])
def test_failed_unprepare_keeps_first_block_until_close(monkeypatch, second):
    import wx_voice as v
    driver = Mock()
    driver.waveOutReset.return_value = 0
    driver.waveOutUnprepareHeader.side_effect = [1, second]
    driver.waveOutClose.return_value = 1
    first, last = [(object(), v._WaveHeader()) for _ in range(2)]
    blocks = [first, last]
    monkeypatch.setattr(v, "_wave_residuals", [(7, blocks)])
    v._cleanup_wave_output(driver, 7, blocks, 0)
    assert v._wave_residuals == [(7, [first, last] if second else [first])]
    assert driver.waveOutClose.call_count == (0 if second else 1)
    driver.waveOutUnprepareHeader.side_effect = None
    driver.waveOutUnprepareHeader.return_value = 1
    driver.waveOutClose.return_value = 0
    v._cleanup_wave_output(driver, 7, blocks, 0)
    assert not v._wave_residuals


@pytest.mark.parametrize("result", [1, 6, 11])
def test_wave_driver_loss_does_not_poison_next_playback(monkeypatch, result):
    import wx_voice as v

    winmm = Mock()
    winmm.waveOutReset.return_value = 0
    winmm.waveOutUnprepareHeader.return_value = result
    winmm.waveOutClose.return_value = 6 if result == 6 else 0
    monkeypatch.setattr(v.c.windll, "winmm", winmm)
    monkeypatch.setattr(v, "_wave_residuals", [(7, [(object(), v._WaveHeader())])])
    assert v.play_voice_pcm(None, b"", lambda: True)
    winmm.waveOutClose.assert_called_once_with(7)
    assert not v._wave_residuals


@pytest.mark.parametrize("channels", [1, 2, 6])
def test_voice_stereo_preshape(channels, monkeypatch):
    import io
    import math
    import struct
    import wave
    import wx_voice

    source = io.BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setparams((channels, 2, 44100, 0, "NONE", "not compressed"))
        cycle = [int(6000 * math.sin(2 * math.pi * i / 100)) for i in range(100)]
        wav.writeframes(b"".join(struct.pack("<" + "h" * channels, value,
                                             *([0] * (channels - 1))) for value in cycle) * 882)
    run = Mock(wraps=wx_voice.subprocess.run)
    monkeypatch.setattr(wx_voice.subprocess, "run", run)
    pcm, seconds = wx_voice.load_voice_pcm(source.getvalue(), rate=48000, channels=2)
    assert run.call_count == 1
    args = run.call_args.args[0]
    chain = args[args.index("-af") + 1]
    assert "highpass=f=80,lowpass=f=5500:p=2" in chain
    assert "alimiter=limit=0.8:level=0:latency=1" in chain
    assert ("pan=stereo|c0=c0|c1=c0" in chain) == (channels == 1)
    if channels == 1:
        assert chain == ("aresample=48000:ochl=mono,highpass=f=80,lowpass=f=5500:p=2,"
                         "acompressor=threshold=0.25:ratio=1.4:attack=8:release=100,"
                         "alimiter=limit=0.8:level=0:latency=1,pan=stereo|c0=c0|c1=c0")
    assert seconds == 2 and len(pcm) == 384000
    samples = memoryview(pcm).cast("h")
    assert max(samples[::2]) > (5500 if channels == 1 else 500)
    if channels == 1:
        assert samples[::2] == samples[1::2]
    else:
        assert not any(samples[1::2])


@pytest.mark.parametrize("raw", [b"", b"invalid audio", b"RIFF",
                                 b"RIFF\x0c\0\0\0WAVEJUNK\xff\xff\xff\x7f"])
def test_invalid_stereo_voice(raw):
    from wx_voice import VoiceGateDeferred, load_voice_pcm

    with pytest.raises(VoiceGateDeferred, match="voice_source_unavailable"):
        load_voice_pcm(raw, rate=48000, channels=2)


def test_voice_failed_probe_keeps_stereo_and_pads_odd_frames(monkeypatch):
    import subprocess
    import wx_voice
    import wx_media

    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: "fixture")
    result = subprocess.CompletedProcess([], 0, bytes(391212))
    run = Mock(side_effect=[subprocess.TimeoutExpired("fixture", 2), result])
    monkeypatch.setattr(wx_voice.subprocess, "run", run)
    pcm, duration = wx_voice.load_voice_pcm(b"opaque", rate=48000, channels=2)
    args = run.call_args.args[0]
    assert "ochl=stereo" in args[args.index("-af") + 1]
    assert len(pcm) == 391216 and duration == len(pcm) / 192000

    assert run.call_args_list[0].kwargs["timeout"] == 1.5


@pytest.mark.parametrize("fmt,codec", [("wav", "pcm_f32le"), ("mp3", "libmp3lame"), ("ogg", "libvorbis")])
def test_voice_mono_probe(fmt, codec, monkeypatch):
    import subprocess
    import wx_media
    import wx_voice

    raw = subprocess.run(
        [wx_media.ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=1", "-ac", "1", "-c:a", codec, "-f", fmt, "pipe:1"],
        stdout=subprocess.PIPE, check=True, timeout=5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    run = Mock(wraps=subprocess.run)
    monkeypatch.setattr(subprocess, "run", run)
    pcm, _ = wx_voice.load_voice_pcm(raw, channels=2)
    assert run.call_count == 2
    probe = run.call_args_list[0].args[0]
    assert probe[probe.index("-frames:a") + 1] == "1"
    args = run.call_args.args[0]
    assert "pan=stereo|c0=c0|c1=c0" in args[args.index("-af") + 1]
    samples = memoryview(pcm).cast("h")
    assert samples[::2] == samples[1::2] and max(samples) > 3500


def test_voice_independent_stereo():
    import io
    import math
    import struct
    import wave
    import wx_voice

    source = io.BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setparams((2, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"".join(struct.pack("<hh", int(3000 * math.sin(math.tau * i / 60)),
                                             int(6000 * math.sin(math.tau * i / 30)))
                                 for i in range(60)) * 400)
    pcm, _ = wx_voice.load_voice_pcm(source.getvalue(), channels=2)
    samples = memoryview(pcm).cast("h")[4800:43200]
    left, right = samples[::2], samples[1::2]
    assert 2800 < max(left) < 3200 and 5600 < max(right) < 6400
    assert sum(x * y for x, y in zip(left, right)) / len(left) == pytest.approx(0, abs=10000)


@pytest.mark.parametrize("budget,elapsed", [(10, 1.5), (1, 1)])
def test_voice_shared_deadline(monkeypatch, budget, elapsed):
    import subprocess
    import wx_voice
    import wx_media

    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: "fixture")
    monkeypatch.setattr(wx_voice, "monotonic", Mock(side_effect=[0, 0, elapsed]))
    run = Mock(side_effect=[subprocess.TimeoutExpired("fixture", elapsed),
                            subprocess.CompletedProcess([], 0, bytes(8))])
    monkeypatch.setattr(subprocess, "run", run)
    if budget == elapsed:
        with pytest.raises(wx_voice.VoiceGateDeferred, match="voice_source_unavailable"):
            wx_voice.load_voice_pcm(b"opaque", channels=2, timeout=budget)
        assert run.call_count == 1
    else:
        wx_voice.load_voice_pcm(b"opaque", channels=2, timeout=budget)
        assert run.call_args.kwargs["timeout"] == budget - elapsed
    assert run.call_args_list[0].kwargs["timeout"] == min(1.5, budget)
