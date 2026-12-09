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
@pytest.mark.parametrize("outcome", ["sent", "deferred", "unknown"])
async def test_group_record_is_serialized_without_sending_an_at_bubble(monkeypatch, outcome):
    from wx_voice import VoiceGateDeferred

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()

    async def deliver(*args):
        assert bridge.send_lock.locked()
        if outcome == "deferred":
            raise VoiceGateDeferred("voice_interrupted")
        if outcome == "unknown":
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


@pytest.mark.parametrize("confirmation, cancel_post, intervention, reason, first_capsule", [
    (False, True, None, "voice_interrupted", None),
    (True, True, None, "voice_cancel_unconfirmed", None),
    (None, True, None, "voice_cancel_unconfirmed", None),
    (False, False, None, "voice_cancel_unconfirmed", None),
    (False, True, "stamp", "input_active", None),
    (False, True, "foreground", "input_active", None),
    (False, True, "key", "input_active", None),
    (False, True, "capsule_stays", "voice_cancel_unconfirmed", None),
    (False, True, None, "voice_interrupted", (50, 70)),
])
def test_voice_gate_checks_input_after_capture_and_requires_cancel_evidence(
        monkeypatch, confirmation, cancel_post, intervention, reason, first_capsule):
    from types import SimpleNamespace
    from wx_voice import VoiceGateDeferred

    calls = []
    desktop = SimpleNamespace(GetForegroundWindow=Mock(return_value=10), GetWindow=lambda *_: 0,
                              GetAsyncKeyState=Mock(return_value=0), PostMessageW=Mock(return_value=cancel_post))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    for key, value in {
        "human_input_stamp": 1, "_keyboard_idle": True, "window_matches": True,
        "_activate_window": True, "_desktop_locked": False, "_notification_blocked": False,
        "_foreground_blocked": None, "_display_required": False, "_gamepad_packets": {},
        "_wait_for_voice_row": confirmation, "play_voice_pcm": False, "_post_click": None, "sleep": None,
    }.items():
        monkeypatch.setattr(wx_desktop, key, Mock(return_value=value))
    edit = SimpleNamespace(IsEnabled=True, IsOffscreen=False, HasKeyboardFocus=True, SetFocus=lambda: True,
                           GetValuePattern=lambda: SimpleNamespace(IsReadOnly=False, Value=""))
    monkeypatch.setattr(wx_desktop, "controls", lambda _: ([edit], []))
    clear_frames = [(50, 70)] * 4 if intervention == "capsule_stays" else [None, None]
    frames = iter([first_capsule, (50, 70), *clear_frames])

    def capture(_):
        if intervention == "stamp":
            wx_desktop.human_input_stamp.return_value = 2
        elif intervention == "foreground":
            desktop.GetForegroundWindow.return_value = 20
        elif intervention == "key":
            desktop.GetAsyncKeyState.return_value = 0x8000
        return next(frames)

    monkeypatch.setattr(wx_desktop, "_recording_capsule", capture)

    def keys(events, pressed):
        calls.extend(events)
        if events[0][1] & 2:
            pressed.clear()
        else:
            pressed.append(events[0][0])
        return True

    monkeypatch.setattr(wx_desktop, "_send_keys", keys)
    with pytest.raises(VoiceGateDeferred, match=reason) as caught:
        wx_desktop._record_voice(None, GROUP, "example", 10, object(), True, 11, "test window",
                                 None, b"", None, 30, lambda: True)
    assert caught.value.allow_text_fallback is (reason != "voice_cancel_unconfirmed")
    if intervention in {"stamp", "foreground", "key"} or first_capsule is not None:
        assert not calls
        desktop.PostMessageW.assert_not_called()
        wx_desktop._wait_for_voice_row.assert_not_called()
    else:
        assert calls == [(0xA5, 1), (0xA5, 3)]
        if not cancel_post or intervention == "capsule_stays":
            wx_desktop._wait_for_voice_row.assert_not_called()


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
        wx_desktop._capture_capsule(42)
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
        assert "waveOutUnprepareHeader" in caplog.text
    if outcome == "close_failed":
        assert not wx_voice._wave_residuals[0][1]
        assert "waveOutClose" in caplog.text
    if outcome != "returned":
        winmm.waveOutReset.return_value = winmm.waveOutClose.return_value = 0
        winmm.waveOutUnprepareHeader.side_effect = None
        winmm.waveOutUnprepareHeader.return_value = 0
        assert wx_voice.play_voice_pcm(device, b"", lambda: True) is True
        assert not wx_voice._wave_residuals


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sent", "deferred", "unknown", "text_failed", "paired",
                                     "paired_unknown", "cancel_unconfirmed", "paired_cancel_unconfirmed"])
async def test_stella_sidecar_falls_back_only_before_voice_send(tmp_path, monkeypatch, outcome):
    import base64
    import struct
    import wave

    import bridge as bridge_module
    from wx_voice import VoiceGateDeferred

    monkeypatch.setattr(bridge_module, "VOICE_TEMP", tmp_path)
    wav_path = tmp_path / "deepseek-example1.wav"
    with wave.open(str(wav_path), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 24)
    raw = wav_path.read_bytes()
    marker = b"WXFB" + struct.pack("<I", 8) + b"example1"
    raw = raw[:4] + struct.pack("<I", len(raw) + len(marker) - 8) + raw[8:] + marker
    wav_path.write_bytes(raw)
    sidecar = wav_path.with_suffix(".wav.txt")
    sidecar.write_text("fallback https://example.com/a?pass_ticket=fixture", encoding="utf-8")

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
    voice = {"file": "base64://" + base64.b64encode(raw).decode()}
    if outcome.startswith("paired"):
        voice["wx_voice_fallback"] = False
    request = send_request(bridge, GROUP, [
        {"type": "at", "data": {"qq": str(bridge.ids.to_num("user", GROUP))}},
        {"type": "record", "data": voice},
    ])
    receipt = await bridge.send_action(request)
    assert receipt["retcode"] == (0 if outcome in ("sent", "deferred", "paired") else 1500)
    if outcome.endswith("cancel_unconfirmed"):
        assert receipt["data"] == {"wx_voice_deferred": "voice_cancel_unconfirmed"}
    if outcome in ("deferred", "text_failed"):
        assert bridge.sender.send.await_count == 1
        assert bridge.sender.send.await_args.args[2].startswith("＠Example fallback")
        assert bridge.sender.send.await_args.args[2] == "＠Example fallback https://example.com/a"
    else:
        bridge.sender.send.assert_not_awaited()
    assert not sidecar.exists()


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
        db.executescript(f"""CREATE TABLE {table} (local_id, local_type, real_sender_id);
            CREATE TABLE Name2Id (user_name);
            INSERT INTO {table} VALUES(1, 34, 9);""")
        monkeypatch.setattr(wx_desktop, "snapshot", lambda *_: nullcontext(db))
        checked = {}
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked) is None
        assert shards[1] not in checked
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(9, 'fixture-self')")
        assert wx_desktop._voice_db_state(reader, GROUP, "fixture-self", baseline, checked) is True


def test_selfcheck_reuses_shard_results_and_refreshes_virtual_mic(monkeypatch):
    import bridge as bridge_module
    import dashboard_data

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    media = Mock(return_value={"shards": {"message_0.db": {"readable": True, "matched": True}},
                               "voice": True, "wxgf": True})
    microphone = Mock(return_value=(False, "virtual_mic_unbound"))
    monkeypatch.setattr(dashboard_data, "media_health", media)
    monkeypatch.setattr(bridge_module, "account_pids", lambda root: ({10}, {10, 11}))
    monkeypatch.setattr(bridge_module, "virtual_mic_status", microphone)
    monkeypatch.setattr(bridge_module.wx_media, "ffmpeg_executable", lambda: "fixture")
    run = Mock(side_effect=AssertionError("unnecessary version check"))
    monkeypatch.setattr(bridge_module.subprocess, "run", run)
    result = bridge.dashboard_selfcheck()
    assert all(result[key] for key in ("database", "key", "weixin", "wxgf", "ffmpeg", "voice_key"))
    assert result["virtual_mic"]["ok"] is False
    assert "未绑定" in result["virtual_mic"]["detail"]
    media.assert_called_once_with(bridge.reader.root, "fixture")
    microphone.assert_called_once_with({10, 11}, bridge.c, force_refresh=True)
    run.assert_not_called()


@pytest.mark.parametrize("invalid", ["oversized", "linked", "mismatched_audio"])
def test_voice_input_ignores_untrusted_sidecars(tmp_path, monkeypatch, invalid):
    import base64
    import os
    import struct
    import wave

    import bridge as bridge_module

    monkeypatch.setattr(bridge_module, "VOICE_TEMP", tmp_path)
    wav_path = tmp_path / "deepseek-example1.wav"
    with wave.open(str(wav_path), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 24)
    raw = wav_path.read_bytes()
    marker = b"WXFB" + struct.pack("<I", 8) + b"example1"
    raw = raw[:4] + struct.pack("<I", len(raw) + len(marker) - 8) + raw[8:] + marker
    if invalid != "mismatched_audio":
        wav_path.write_bytes(raw)
    sidecar = wav_path.with_suffix(".wav.txt")
    outside = tmp_path / "unrelated.txt"
    outside.write_text("sensitive fixture", encoding="utf-8")
    if invalid == "linked":
        os.link(outside, sidecar)
    else:
        sidecar.write_bytes(b"x" * (65537 if invalid == "oversized" else 5))
    source = "base64://" + base64.b64encode(raw).decode()
    with bridge_module.voice_input(source) as (audio, text):
        assert audio == raw
        assert text == ""
    assert outside.read_text(encoding="utf-8") == "sensitive fixture"
    assert sidecar.exists()


@pytest.mark.asyncio
async def test_group_voice_status_resolves_sqlite_id_before_probing_desktop(monkeypatch):
    from types import SimpleNamespace

    import bridge as bridge_module
    from aiohttp import WSMsgType
    from wx_sender import Sender

    bridge = bridge_tests.DeliveryV11Tests().bridge_for()
    bridge.reader.names[GROUP] = "Fixture group"
    bridge.sender = Mock(spec=Sender, pending=None, media_idle_sec=30, root=None)
    bridge.respond = AsyncMock()
    monkeypatch.setattr(bridge_module, "account_pids", lambda _: (None, []))
    monkeypatch.setattr(wx_desktop, "status_voice", lambda *_: (True, "idle"))
    probe = Mock(return_value=object())
    monkeypatch.setattr(wx_desktop, "_target", probe)

    async def frames():
        yield SimpleNamespace(type=WSMsgType.TEXT, json=lambda: {
            "action": "get_status", "params": {"group_id": peer_key(bridge, GROUP)[1]}, "echo": "fixture",
        })

    await bridge.receive(frames(), None)
    assert bridge.respond.await_args.args[3]["wx_voice_ready"] is True
    assert probe.call_args.args[1] == GROUP
