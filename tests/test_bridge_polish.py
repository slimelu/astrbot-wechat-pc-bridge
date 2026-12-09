from datetime import datetime
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import wx_media
import wx_reader
import wx_sender


def test_wxgf_decodes_png_and_uses_hidden_bounded_ffmpeg(monkeypatch):
    wxgf = b"wxgf\x00\x00\x01image-data"
    encrypted = bytes(byte ^ 42 for byte in wxgf)
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x03"
    commands = []

    def convert(args, **kwargs):
        commands.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, png)

    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: "ffmpeg.exe", raising=False)
    monkeypatch.setattr(subprocess, "run", convert)
    assert wx_media.decrypt_dat(encrypted, None, 42) == (png, "png")
    args, options = commands[0]
    assert args[args.index("-f") + 1] == "hevc"
    assert options["timeout"] <= 4
    assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
    assert options["input"] == wxgf


def test_landed_wxgf_uses_thumbnail_on_failure_without_waiting(tmp_path, monkeypatch):
    digest, md5 = "fixture_chat", hashlib.md5(b"test").hexdigest()
    now = int(datetime.now().timestamp())
    images = tmp_path / "msg/attach" / digest / datetime.fromtimestamp(now).strftime("%Y-%m") / "Img"
    images.mkdir(parents=True)
    (images / f"{md5}.dat").write_bytes(bytes(byte ^ 42 for byte in b"wxgfdata"))
    thumb = b"\xff\xd8\xfftest"
    (images / f"{md5}_t.dat").write_bytes(bytes(byte ^ 42 for byte in thumb))
    monkeypatch.setattr(wx_media, "DATA", tmp_path)
    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: None, raising=False)
    monkeypatch.setattr(wx_reader.time, "sleep", lambda _: (_ for _ in ()).throw(AssertionError("waited")))
    reader = wx_reader.Reader(tmp_path / "db_storage", {})
    result = reader.cached_group_image(digest, (now, f'<img md5="{md5}"/>', None, None))
    assert result.read_bytes() == thumb

    thumbnail = images / f"{md5}_t.dat"
    thumbnail.unlink()
    assert wx_media.cache_image(tmp_path, digest, [md5], now, {}, allow_thumb=True) is wx_media.WXGF_UNAVAILABLE

    original = images / f"{md5}.dat"
    original.write_bytes(b"")
    assert wx_media.cache_image(tmp_path, digest, [md5], now, {}, allow_thumb=False) is None
    assert wx_media.cache_image(tmp_path, digest, [md5], now, {}, allow_thumb=True) is None

    (images / f"{md5}_h.dat").write_bytes(bytes(byte ^ 42 for byte in b"wxgfdata"))
    full = b"\xff\xd8\xfffull"
    original.write_bytes(full)
    result = wx_media.cache_image(tmp_path, digest, [md5], now, {}, allow_thumb=False)
    assert result.read_bytes() == full


def test_account_pid_fallback_ttl_and_tree_change(tmp_path, monkeypatch):
    message = tmp_path / "message"
    message.mkdir()
    primary = message / "message_0.db"
    primary.touch()
    (message / "message_0.db-wal").touch()
    parents = {9: 0, 11: 9}
    monkeypatch.setattr(wx_sender, "_weixin_parents", lambda: parents.copy())
    now = [100.0]
    monkeypatch.setattr(wx_sender.time, "monotonic", lambda: now[0])
    scanned = []

    def holders(files):
        files = list(map(Path, files))
        scanned.append(files)
        return {9} if len(files) > 1 else set()

    monkeypatch.setattr(wx_sender, "_restart_manager_pids", holders, raising=False)
    assert wx_sender.account_pids(tmp_path) == ({9}, {9: 0, 11: 9})
    assert scanned[0] == [primary]
    assert len(scanned) == 2
    wx_sender.account_pids(tmp_path)
    assert len(scanned) == 2
    parents[12] = 9
    assert 12 in wx_sender.account_pids(tmp_path)[1]
    now[0] += 46
    wx_sender.account_pids(tmp_path)
    assert len(scanned) == 6


def test_window_mismatch_rescans_other_shard_holders(tmp_path, monkeypatch):
    message = tmp_path / "message"
    message.mkdir()
    (message / "message_0.db").touch()
    (message / "message_1.db").touch()
    monkeypatch.setattr(wx_sender, "_weixin_parents", lambda: {9: 0, 11: 9})
    monkeypatch.setattr(wx_sender, "_restart_manager_pids", lambda files: {9} if len(files) == 1 else {9, 11})
    selected = object()
    monkeypatch.setattr(wx_sender, "_scan_group_window",
                        lambda holders, *_: selected if 11 in holders else None)
    assert wx_sender.find_group_window(tmp_path, "fixture", "title") is selected
    assert wx_sender.account_pids(tmp_path)[0] == {9, 11}


def test_postmessage_only_avoids_recent_input_on_target_foreground(monkeypatch):
    import wx_desktop

    foreground = [0]
    monkeypatch.setattr(wx_sender.user32, "GetForegroundWindow", lambda: foreground[0])
    monkeypatch.setattr(wx_desktop, "_session_locked", lambda: False)
    monkeypatch.setattr(wx_desktop, "_keyboard_idle", lambda minimum: False)
    assert wx_sender._idle_for_post(42)
    foreground[0] = 42
    assert not wx_sender._idle_for_post(42)


def test_postmessage_stops_typing_when_user_takes_over(tmp_path, monkeypatch):
    posted = []

    def client_rect(_, rect):
        rect._obj.right, rect._obj.bottom = 500, 400
        return True

    def post(_, message, value, coordinates):
        posted.append((message, value))
        return True

    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: (0x0102, ord("A")) not in posted)
    monkeypatch.setattr(wx_sender, "_FOCUSED_HWNDS", {42: None})
    monkeypatch.setattr(wx_sender.user32, "GetForegroundWindow", lambda: 0)
    monkeypatch.setattr(wx_sender.user32, "GetClientRect", client_rect)
    monkeypatch.setattr(wx_sender.user32, "GetDpiForWindow", lambda _: 96)
    monkeypatch.setattr(wx_sender.user32, "SetThreadDpiAwarenessContext", lambda _: None)
    monkeypatch.setattr(wx_sender.user32, "PostMessageW", Mock(side_effect=post))
    monkeypatch.setattr(wx_sender.time, "sleep", lambda _: None)
    with pytest.raises(wx_sender.SendFailure):
        wx_sender.send_postmessage(tmp_path, 42, "AB", lambda: True)
    assert [value for message, value in posted if message == 0x0102] == [ord("A")]
    assert all(message != 0x0100 for message, _ in posted)


REAL_FULLSCREEN_BUSY = wx_sender._fullscreen_busy


@pytest.fixture
def postmessage_window(monkeypatch, tmp_path):
    def client_rect(_, rect):
        rect._obj.right = 500
        rect._obj.bottom = 400
        return True

    desktop = Mock()
    desktop.GetForegroundWindow.return_value = 24
    desktop.GetWindow.return_value = None
    desktop.GetClientRect.side_effect = client_rect
    desktop.GetDpiForWindow.return_value = 96
    desktop.SetThreadDpiAwarenessContext.return_value = None
    desktop.PostMessageW.return_value = True
    monkeypatch.setattr(wx_sender, "user32", desktop)
    monkeypatch.setattr(wx_sender, "_FOCUSED_HWNDS", {})
    monkeypatch.setattr(wx_sender, "_fullscreen_busy", Mock(return_value=False), raising=False)
    monkeypatch.setattr(wx_sender.time, "sleep", lambda _: None)
    stamp = Mock()
    monkeypatch.setattr(wx_sender, "_db_stamp", stamp)

    def send(**kwargs):
        return wx_sender.send_postmessage(tmp_path, 42, "AB", lambda: True, **kwargs)

    return desktop, stamp, send


POST_KEYS = [(0x0102, ord("A")), (0x0102, ord("B")), (0x0100, 13), (0x0101, 13)]
POST_CLICK = [(0x0200, 0), (0x0201, 1), (0x0202, 0)]


def posted_messages(desktop):
    return [call.args[1:3] for call in desktop.PostMessageW.call_args_list]


@pytest.mark.parametrize("expired", [False, True])
def test_cached_postmessage_stops_without_deleting_after_takeover(
        postmessage_window, tmp_path, monkeypatch, expired):
    import wx_desktop

    desktop, _, _ = postmessage_window
    stamp = [1]
    active = [True]
    monkeypatch.setattr(wx_desktop, "human_input_stamp", lambda: stamp[0])
    wx_sender._FOCUSED_HWNDS[42] = stamp[0]

    def post(_, message, value, coordinates):
        if message == 0x0102 and value == ord("A"):
            desktop.GetForegroundWindow.return_value = 42
            stamp[0] += 1
            wx_sender.observe_foreground()
            desktop.GetForegroundWindow.return_value = 24
            active[0] = not expired
        return True

    desktop.PostMessageW.side_effect = post

    def send():
        return wx_sender.send_postmessage(tmp_path, 42, "AB", lambda: active[0])

    if expired:
        assert send() is False
    else:
        with pytest.raises(wx_sender.SendFailure, match="typed=1"):
            send()
    assert posted_messages(desktop) == POST_KEYS[:1]


def test_postmessage_accepts_dispatched_enter_when_database_refresh_times_out(
        postmessage_window, caplog):
    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    stamp.return_value = [("message_0.db", 1, 1)]

    assert send() is True
    assert posted_messages(desktop) == POST_KEYS
    assert "未观测到本地消息库刷新" in caplog.text
    assert 42 not in wx_sender._FOCUSED_HWNDS


@pytest.mark.parametrize("action, typed", [
    ("motion", None), ("key", 1), ("click", 2),
])
def test_foreground_text_activity(postmessage_window, monkeypatch, tmp_path, action, typed):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    now = [100.0]
    position = [0]
    buttons = [0]
    monkeypatch.setattr(wx_desktop, "DATA", tmp_path)
    monkeypatch.setattr(wx_desktop, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_sender.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_sender.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monitor = wx_desktop._InputMonitor()
    monitor.monitor_ready = True
    monkeypatch.setattr(monitor.thread, "is_alive", lambda: True)
    monkeypatch.setattr(monitor, "_publish", lambda: None)
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", monitor)
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    wx_sender._FOCUSED_HWNDS[42] = None
    desktop.GetGUIThreadInfo.return_value = True
    desktop.GetAsyncKeyState.side_effect = lambda vk: buttons[0] if vk == 1 else 0

    def cursor(point):
        point._obj.x = position[0]
        return True

    desktop.GetCursorPos.side_effect = cursor
    monitor._poll_cursor()
    now[0] += 4.0
    stamp.side_effect = [1, 2]
    first_char = []

    def post(_, message, value, coordinates):
        if message == 0x0102 and value == ord("A"):
            desktop.GetForegroundWindow.return_value = 42
            first_char.append(now[0])
            if action == "motion":
                position[0] += 3
                monitor._poll_cursor()
                assert not wx_desktop._keyboard_idle(3.0)
            elif action == "key":
                key = wx_desktop.RAWKEYBOARD(VKey=0x41)
                header = wx_desktop.RAWINPUTHEADER(dwType=wx_desktop.RIM_TYPEKEYBOARD,
                                                   hDevice=1, dwSize=wx_desktop.c.sizeof(wx_desktop.RAWINPUTHEADER)
                                                   + wx_desktop.c.sizeof(key))
                monitor._raw_packet(bytes(header) + bytes(key), sniffing=False)
        if message == 0x0102 and value == ord("B") and action == "click":
            buttons[0] = 0x8000
            monitor._poll_cursor()
            buttons[0] = 0
        return True

    desktop.PostMessageW.side_effect = post
    if typed is None:
        assert send()
        assert posted_messages(desktop) == POST_KEYS
        assert first_char[0] >= 103.0
        assert wx_desktop._typing_or_click_idle(3.0)
    else:
        with pytest.raises(wx_sender.SendFailure, match=f"typed={typed}"):
            send()
        assert posted_messages(desktop) == POST_KEYS[:typed]


@pytest.mark.parametrize("visible, matches, recovered", [(True, 1, True), (False, 1, False),
                                                         (True, 2, False), (True, 1, False)])
def test_uia_window_retry_and_diagnostics(tmp_path, monkeypatch, caplog, visible, matches, recovered):
    family = {9}
    selected = object()
    get_window = Mock(side_effect=[None, selected if recovered else None])
    monkeypatch.setattr(wx_sender, "account_pids", Mock(return_value=(family, family)))
    monkeypatch.setattr(wx_sender, "_invalidate_account_pids", Mock(return_value=False))
    monkeypatch.setattr(wx_sender, "_scan_group_window", get_window)
    native = Mock(return_value=[(42 + i, 9, "fixture-title", visible) for i in range(matches)])
    monkeypatch.setattr(wx_sender, "_native_chat_windows", native)
    monkeypatch.setattr(wx_sender.user32, "IsIconic", Mock(return_value=not visible))
    pause = Mock()
    monkeypatch.setattr(wx_sender.time, "sleep", pause)
    with caplog.at_level("INFO"):
        if recovered:
            assert wx_sender.find_group_window(tmp_path, "fixture", "fixture-title") is selected
        else:
            with pytest.raises(wx_sender.WindowMissing):
                wx_sender.find_group_window(tmp_path, "fixture", "fixture-title")
            assert f"minimized={not visible} matched={matches}" in caplog.text
            assert "fixture-title" not in caplog.text
    native.assert_called_once_with(family, {"fixture-title"}, chat_class=True)
    if visible and matches == 1:
        pause.assert_called_once_with(0.08)
        assert get_window.call_count == 2
    else:
        pause.assert_not_called()
        get_window.assert_called_once()


def test_postmessage_first_send_and_foreground_touch_require_click(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    stamp.side_effect = [[1], [2], [2], [3], [3], [4]]

    assert send() is True
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    desktop.PostMessageW.reset_mock()
    wx_sender._fullscreen_busy.return_value = True
    assert send() is True
    assert posted_messages(desktop) == POST_KEYS

    wx_sender._fullscreen_busy.return_value = False
    desktop.GetForegroundWindow.return_value = 42
    monitor.last_human_mono = now[0]
    monitor._poll_cursor()
    desktop.GetForegroundWindow.return_value = 24
    desktop.PostMessageW.reset_mock()
    assert send() is True
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS


def test_db_stamp_only_tracks_numbered_main_databases_and_wals(tmp_path):
    directory = tmp_path / "message"
    directory.mkdir()
    main = directory / "message_0.db"
    main.write_bytes(b"db")
    before = wx_sender._db_stamp(tmp_path)
    for name in ("message_0.db-incremental.material", "message_0.db-first.material",
                 "message_0.db-last.material", "message_0.db-shm", "message_fts.db",
                 "message_fts.db-wal", "message_resource.db"):
        (directory / name).write_bytes(b"aux")
    assert wx_sender._db_stamp(tmp_path) == before
    (directory / "message_0.db-wal").write_bytes(b"wal")
    after = wx_sender._db_stamp(tmp_path)
    assert after != before
    main.write_bytes(b"updated")
    assert wx_sender._db_stamp(tmp_path) != after


@pytest.mark.parametrize("locked", [True, False])
def test_postmessage_refocus_at_null_foreground(postmessage_window, refocus_clock, monkeypatch, locked):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    now, _ = refocus_clock
    desktop.GetForegroundWindow.return_value = 0
    monkeypatch.setattr(wx_desktop, "_session_locked", lambda: locked)
    monkeypatch.setattr(wx_desktop, "_raw_input_tick", lambda: (1000, True))
    monkeypatch.setattr(wx_desktop.kernel, "GetTickCount", lambda: 4000)
    stamp.side_effect = [[1], [2]]
    if locked:
        assert send()
        assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    else:
        with pytest.raises(wx_sender.SendDeferred):
            send()
        assert now[0] == pytest.approx(103.2)
        desktop.PostMessageW.assert_not_called()
    desktop.GetGUIThreadInfo.assert_not_called()
    desktop.SetWindowPos.assert_not_called()


@pytest.mark.parametrize("monitor_ready", [False, True])
def test_lock_screen_idle_uses_session_tick(
        postmessage_window, refocus_clock, monkeypatch, monitor_ready):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    monitor.monitor_ready = monitor_ready
    desktop.GetForegroundWindow.return_value = 0
    monkeypatch.setattr(wx_desktop, "_session_locked", lambda: True)
    monkeypatch.setattr(wx_desktop, "_raw_input_tick", lambda: (1000, True))
    monkeypatch.setattr(wx_desktop.kernel, "GetTickCount", lambda: 3800 + round((now[0] - 100) * 1000))
    stamp.side_effect = [[1], [2]]
    click_time = []

    def post(_, message, value, coordinates):
        if message == 0x0201:
            click_time.append(now[0])
        return True

    desktop.PostMessageW.side_effect = post
    assert send()
    assert click_time == [pytest.approx(100.2)]
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS


def test_foreground_handoff_during_fullscreen_probe_waits(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    stamp.side_effect = [[1], [2]]

    def probe(_):
        if wx_sender._fullscreen_busy.call_count == 1:
            desktop.GetForegroundWindow.return_value = 0
            return True
        return False

    now, _ = refocus_clock
    wx_sender._fullscreen_busy.side_effect = probe
    foreground = desktop.GetForegroundWindow
    foreground.side_effect = lambda: 24 if now[0] >= 100.05 else foreground.return_value
    assert send()
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS


def test_foreground_touch_during_stamp_wait_does_not_cache_focus(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock

    def read_stamp(_):
        if stamp.call_count == 2:
            desktop.GetForegroundWindow.return_value = 42
            monitor.last_human_mono = now[0]
            monitor._poll_cursor()
            desktop.GetForegroundWindow.return_value = 24
        return [1] if stamp.call_count == 1 else [2 if stamp.call_count <= 3 else 3]

    stamp.side_effect = read_stamp
    for _ in range(2):
        desktop.PostMessageW.reset_mock()
        assert send()
        assert posted_messages(desktop) == POST_CLICK + POST_KEYS


@pytest.fixture
def refocus_clock(postmessage_window, monkeypatch, tmp_path):
    import wx_desktop

    desktop, _, _ = postmessage_window
    now = [100.0]
    monkeypatch.setattr(wx_sender.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_sender.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(wx_desktop, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_desktop, "DATA", tmp_path)
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    monitor = wx_desktop._InputMonitor()
    monitor.monitor_ready = True
    monitor.last_human_mono = monitor.last_action_mono = 96.0
    monkeypatch.setattr(monitor.thread, "is_alive", lambda: True)
    monkeypatch.setattr(monitor, "_publish", lambda: None)
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", monitor)
    monkeypatch.setattr(wx_desktop, "_session_locked", lambda: False)
    desktop.GetAsyncKeyState.return_value = 0
    desktop.GetWindowThreadProcessId.return_value = 8
    desktop.GetGUIThreadInfo.return_value = True
    return now, monitor


@pytest.mark.parametrize("activity", [
    "fullscreen", "foreground_motion", "foreground_key", "recent_key", "recent_click",
    "left_held", "right_held",
    "move_size", "popup_menu", "mouse_capture",
])
def test_postmessage_focus_recovery_defers_when_unsafe(
        postmessage_window, monkeypatch, refocus_clock, activity):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    stamp.return_value = [1]
    assert send()
    assert 42 not in wx_sender._FOCUSED_HWNDS
    assert stamp.call_count == 9
    assert posted_messages(desktop) == POST_KEYS

    desktop.PostMessageW.reset_mock()
    now, monitor = refocus_clock
    started = now[0]
    desktop.GetForegroundWindow.return_value = 42 if activity.startswith("foreground_") else 24
    cursor_x = 0

    def cursor(point):
        point._obj.x = cursor_x
        return True

    desktop.GetCursorPos.side_effect = cursor
    monitor._poll_cursor()
    if activity == "foreground_motion":
        cursor_x += 3
    wx_sender._fullscreen_busy.return_value = activity == "fullscreen"

    def sleep(seconds):
        nonlocal cursor_x
        now[0] += seconds
        if activity == "foreground_motion":
            cursor_x += 3
        elif activity in {"recent_key", "foreground_key"}:
            record_action(wx_desktop.RIM_TYPEKEYBOARD, wx_desktop.RAWKEYBOARD(VKey=0x41))
        elif activity == "recent_click":
            mouse = wx_desktop.RAWMOUSE()
            mouse.usButtonFlags = 1
            record_action(wx_desktop.RIM_TYPEMOUSE, mouse)

    def record_action(kind, payload):
        header = wx_desktop.RAWINPUTHEADER(dwType=kind, hDevice=1,
                                           dwSize=wx_desktop.c.sizeof(wx_desktop.RAWINPUTHEADER)
                                           + wx_desktop.c.sizeof(payload))
        monitor._raw_packet(bytes(header) + bytes(payload), sniffing=False)

    def gui_info(_, info):
        info._obj.flags = {"move_size": 0x02, "popup_menu": 0x10}.get(activity, 0)
        if activity == "mouse_capture":
            info._obj.capture = 24
        return True

    if activity in {"recent_key", "recent_click", "foreground_key"}:
        monitor.last_action_mono = started - 2.0
    held_button = {"left_held": 1, "right_held": 2}.get(activity)
    desktop.GetAsyncKeyState.side_effect = lambda vk: 0x8000 if vk == held_button else 0
    desktop.GetGUIThreadInfo.side_effect = gui_info
    monkeypatch.setattr(wx_sender.time, "sleep", sleep)
    with pytest.raises(wx_sender.SendDeferred) as deferred:
        send()
    assert deferred.value.code == "input_busy"
    assert now[0] - started == pytest.approx(0.0 if activity == "fullscreen" else 3.2)
    assert 42 not in wx_sender._FOCUSED_HWNDS
    desktop.PostMessageW.assert_not_called()


def test_postmessage_focus_recovery_respects_deadline_after_preparation(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, _ = refocus_clock
    stamp.return_value = [1]

    def prepare():
        now[0] += 3.3
        return True

    with pytest.raises(wx_sender.SendDeferred) as deferred:
        send(target_ready=prepare)

    assert deferred.value.code == "input_busy"
    desktop.PostMessageW.assert_not_called()


def test_postmessage_focus_recovery_waits_for_quiet(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    stamp.side_effect = [[1], [2]]
    monitor.last_action_mono = 97.2
    clicked_at = []

    def post(_, message, value, coordinates):
        if message == 0x0201:
            clicked_at.append(now[0])
        return True

    desktop.PostMessageW.side_effect = post
    assert send() is True
    assert len(clicked_at) == 1
    assert 100.2 <= clicked_at[0] <= 100.25
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS


@pytest.mark.parametrize("activation_delay", [0.06, 0.25, None], ids=["settle", "before_return", "after_return"])
def test_postmessage_keeps_focus_after_async_self_activation(
        postmessage_window, refocus_clock, activation_delay):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    monitor.last_human_mono = monitor.last_action_mono = now[0] - 37000
    stamp.side_effect = [[1], [2], [2], [3], [3], [4]]
    activation_at = []

    def post(_, message, value, coordinates):
        if message == 0x0201 and activation_delay is not None:
            activation_at.append(now[0] + activation_delay)
        if message == 0x0101 and value == 13 and not activation_at:
            activation_at.append(now[0] + 0.05)
        return True

    def foreground():
        return 42 if activation_at and now[0] >= activation_at[0] else 24

    desktop.PostMessageW.side_effect = post
    desktop.GetForegroundWindow.side_effect = foreground
    desktop.GetWindow.side_effect = lambda ref, _: 42 if ref == 24 and foreground() == 42 else None
    assert send()
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    assert desktop.SetWindowPos.called
    assert all(call.args[-1] & 0x4000 for call in desktop.SetWindowPos.call_args_list)

    now[0] = max(now[0], activation_at[0])
    monitor._poll_cursor()
    for _ in range(2):
        desktop.PostMessageW.reset_mock()
        assert send()
        assert posted_messages(desktop) == POST_KEYS


def test_postmessage_waiting_input_does_not_invalidate_later_self_activation(
        postmessage_window, refocus_clock, monkeypatch):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    monitor.last_action_mono = 97.1
    stamp.side_effect = [[1], [2], [2], [3]]

    def sleep(seconds):
        if now[0] == 100.0:
            monitor.last_human_mono = monitor.last_action_mono = now[0] + seconds
        now[0] += seconds

    def post(_, message, value, coordinates):
        if message == 0x0202:
            desktop.GetForegroundWindow.return_value = 42
        return True

    monkeypatch.setattr(wx_sender.time, "sleep", sleep)
    desktop.PostMessageW.side_effect = post
    assert send()
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    desktop.PostMessageW.reset_mock()
    assert send()
    assert posted_messages(desktop) == POST_KEYS


def test_postmessage_refocuses_idle_target_in_foreground(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    desktop.GetForegroundWindow.return_value = 42
    stamp.side_effect = [[1], [2]]

    assert send()
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    desktop.SetWindowPos.assert_not_called()


@pytest.mark.parametrize("locked, session_idle, foreground", [
    (False, True, 24), (True, True, 24), (True, False, 24), (True, True, 42),
])
def test_refocus_not_present_with_nonzero_foreground(
        postmessage_window, refocus_clock, monkeypatch, locked, session_idle, foreground):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    desktop.GetForegroundWindow.return_value = foreground
    monkeypatch.setattr(wx_sender, "_fullscreen_busy", REAL_FULLSCREEN_BUSY)
    monkeypatch.setattr(wx_desktop, "_notification_blocked", lambda: "screen_locked")
    monkeypatch.setattr(wx_desktop, "_foreground_blocked", Mock(return_value="fullscreen_window"))
    monkeypatch.setattr(wx_desktop, "_session_locked", lambda: locked)
    monkeypatch.setattr(wx_desktop, "_raw_input_tick", lambda: (1000, True))
    monkeypatch.setattr(wx_desktop.kernel, "GetTickCount", lambda: 4000 if session_idle else 3999)
    monitor.monitor_ready = not locked
    stamp.side_effect = [[1], [2]]

    if session_idle:
        assert send()
        assert now[0] < 101
        assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    else:
        with pytest.raises(wx_sender.SendDeferred) as deferred:
            send()
        assert deferred.value.code == "input_busy"
        desktop.PostMessageW.assert_not_called()


@pytest.mark.parametrize("notification", [None, "fullscreen_window", "fullscreen_d3d", "presentation_mode"])
def test_refocus_maximized_target_still_respects_notification_state(
        postmessage_window, refocus_clock, monkeypatch, notification):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    desktop.GetForegroundWindow.return_value = 42
    monkeypatch.setattr(wx_sender, "_fullscreen_busy", REAL_FULLSCREEN_BUSY)
    monkeypatch.setattr(wx_desktop, "_notification_blocked", lambda: notification)
    monkeypatch.setattr(wx_desktop, "_foreground_blocked", lambda target: None if target == 42 else "fullscreen_window")
    stamp.side_effect = [[1], [2]]
    if notification is None:
        assert send()
        assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    else:
        with pytest.raises(wx_sender.SendDeferred) as deferred:
            send()
        assert deferred.value.code == "input_busy"
        desktop.PostMessageW.assert_not_called()


def test_postmessage_refocus_defers_when_user_takes_foreground(postmessage_window, refocus_clock):
    desktop, _, send = postmessage_window
    now, monitor = refocus_clock

    def post(_, message, value, coordinates):
        if message == 0x0202:
            desktop.GetForegroundWindow.return_value = 42
            monitor.last_human_mono = now[0]
        return True

    desktop.PostMessageW.side_effect = post
    with pytest.raises(wx_sender.SendDeferred) as deferred:
        send()

    assert deferred.value.code == "input_busy"
    assert posted_messages(desktop) == POST_CLICK
    assert 42 not in wx_sender._FOCUSED_HWNDS


def test_postmessage_refocus_stops_after_brief_user_takeover(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    stamp.side_effect = [[1], [2]]

    def post(_, message, value, coordinates):
        if message == 0x0102 and value == ord("A"):
            desktop.GetForegroundWindow.return_value = 42
            monitor.last_human_mono = monitor.last_action_mono = now[0]
            wx_sender.observe_foreground()
            desktop.GetForegroundWindow.return_value = 24
        return True

    desktop.PostMessageW.side_effect = post
    with pytest.raises(wx_sender.SendFailure, match="typed=1"):
        send()
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS[:1]


def test_postmessage_focus_recovery_sinks_each_raise_during_mouse_motion(
        postmessage_window, monkeypatch, refocus_clock):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    stamp.return_value = [1]
    assert send()
    assert 42 not in wx_sender._FOCUSED_HWNDS

    desktop.PostMessageW.reset_mock()
    stamp.side_effect = [[1], [2], [2], [3]]
    now, monitor = refocus_clock
    started = now[0]
    position = [0]
    raise_at = iter([0.012, 0.112])
    next_raise = next(raise_at)
    events = []
    chain = {24: 9}

    def cursor(point):
        point._obj.x = position[0]
        return True

    def post(_, message, value, coordinates):
        if message == 0x0201:
            events.append(("click", now[0] - started))
        if message == 0x0102 and value == ord("A"):
            events.append(("type", now[0] - started))
        if message == 0x0101 and value == 13:
            events.append(("return", now[0] - started))
            chain[9] = 42
        return True

    def sleep(seconds):
        nonlocal next_raise
        now[0] += seconds
        position[0] += 3
        monitor._poll_cursor()
        if next_raise is not None and now[0] - started >= next_raise:
            events.append(("raise", next_raise))
            chain[9] = 42
            next_raise = next(raise_at, None)

    def sink(*args):
        events.append(("sink", now[0] - started))
        return chain.pop(9) == 42

    desktop.PostMessageW.side_effect = post
    desktop.GetCursorPos.side_effect = cursor
    monitor._poll_cursor()
    position[0] += 3
    assert not wx_desktop._keyboard_idle(3.0)
    monitor.last_action_mono = started - 3.1
    desktop.GetWindow.side_effect = lambda hwnd, direction: chain.get(hwnd)
    desktop.SetWindowPos.side_effect = sink
    monkeypatch.setattr(wx_sender.time, "sleep", sleep)

    assert send() is True
    assert [event for event, _ in events] == ["click", "raise", "sink", "raise", "sink", "type", "return", "sink"]
    for raised, sunk in [(events[1][1], events[2][1]), (events[3][1], events[4][1])]:
        assert 0 <= sunk - raised <= 0.005
    assert events[5][1] == pytest.approx(0.12)
    assert 42 in wx_sender._FOCUSED_HWNDS
    assert posted_messages(desktop) == POST_CLICK + POST_KEYS
    for call in desktop.SetWindowPos.call_args_list:
        hwnd, bottom, x, y, width, height, flags = call.args
        assert (hwnd, bottom.value, x, y, width, height, flags) == (42, 1, 0, 0, 0, 0, 0x4413)

    desktop.PostMessageW.reset_mock()
    assert send() is True
    assert posted_messages(desktop) == POST_KEYS


def test_postmessage_waits_if_activity_starts_during_preparation(postmessage_window, monkeypatch):
    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    now = [100.0]
    monkeypatch.setattr(wx_sender.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_sender.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    import wx_desktop

    stamp.side_effect = [1, 2, 3]
    monkeypatch.setattr(wx_desktop, "_typing_or_click_idle", lambda _: True)
    monkeypatch.setattr(wx_sender, "_idle_for_post",
                        lambda _: not stamp.called or now[0] >= 100.2)
    first_post = []
    desktop.PostMessageW.side_effect = lambda *args: (first_post.append(now[0]), True)[1]

    assert send()
    assert first_post[0] >= 100.2
    assert posted_messages(desktop) == POST_KEYS


def test_postmessage_does_not_wait_out_recent_editing(postmessage_window, monkeypatch):
    import wx_desktop

    monitor = Mock(monitor_ready=True, thread=Mock(is_alive=Mock(return_value=True)))
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", monitor)
    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: not stamp.called)
    monkeypatch.setattr(wx_desktop, "_typing_or_click_idle", lambda _: False)

    with pytest.raises(wx_sender.SendDeferred, match="近期有键鼠输入"):
        send()
    desktop.PostMessageW.assert_not_called()


def test_postmessage_late_wait_respects_one_budget(postmessage_window, monkeypatch):
    import wx_desktop

    monitor = Mock(monitor_ready=True, thread=Mock(is_alive=Mock(return_value=True)))
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", monitor)
    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    now = [100.0]
    monkeypatch.setattr(wx_sender.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(wx_sender.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(wx_desktop, "_typing_or_click_idle", lambda _: True)
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: not stamp.called and now[0] >= 102.0)

    with pytest.raises(wx_sender.SendDeferred) as error:
        send()
    assert error.value.code == "input_busy"
    assert now[0] == pytest.approx(103.2)
    desktop.PostMessageW.assert_not_called()


def test_missing_window_does_not_hide_native_enumeration_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_sender, "account_pids", Mock(return_value=({1}, {1})))
    monkeypatch.setattr(wx_sender, "_invalidate_account_pids", Mock(return_value=False))
    monkeypatch.setattr(wx_sender, "_scan_group_window", Mock(return_value=None))
    monkeypatch.setattr(wx_sender.user32, "EnumWindows", Mock(return_value=False))

    with pytest.raises(wx_sender.SendFailure, match="无法枚举") as error:
        wx_sender.find_group_window(tmp_path, "fixture", "fixture-title")
    assert not isinstance(error.value, wx_sender.WindowMissing)


def test_missing_window_title_drift_remains_a_send_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_sender, "account_pids", Mock(return_value=({1}, {1})))
    monkeypatch.setattr(wx_sender, "_invalidate_account_pids", Mock(return_value=False))
    monkeypatch.setattr(wx_sender, "_scan_group_window", Mock(return_value=None))
    monkeypatch.setattr(wx_sender, "_native_chat_windows", Mock(return_value=[]))
    child = Mock(ProcessId=1, AutomationId="ChatSingleWindowfixture")
    monkeypatch.setattr(wx_sender.auto, "GetRootControl", Mock(return_value=Mock(
        GetChildren=Mock(return_value=[child]))))

    with pytest.raises(wx_sender.WindowMissing) as error:
        wx_sender.find_group_window(tmp_path, "fixture", "fixture-title")
    assert not error.value.unavailable


def test_postmessage_sensor_outage_remains_alertable(postmessage_window, monkeypatch):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: not stamp.called)
    monkeypatch.setattr(wx_desktop, "_typing_or_click_idle", lambda _: False)
    monkeypatch.setattr(wx_desktop, "_INPUT_MONITOR", None)

    with pytest.raises(wx_sender.SendFailure, match="输入监测不可用") as error:
        send()
    assert not isinstance(error.value, wx_sender.SendDeferred)
    desktop.PostMessageW.assert_not_called()

def test_group_history_matches_raw_body_then_redacts(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    import wx_history
    from wx_crypto import reader_snapshot

    group = "10000012@chatroom"
    hidden = "1234567"
    readable = "123456"
    row = (1, 1, 60, "fixture-member", 1, f"Price {readable}, reference {hidden}", None)
    reader = SimpleNamespace(config={"allowed_groups": [group]}, shards=lambda: ["test"],
                             nicknames={}, cards={})
    monkeypatch.setattr(reader_snapshot, "read_keys", lambda: {"test": object()})
    monkeypatch.setattr(wx_history, "group_table", lambda *_: nullcontext((object(), "test")))
    monkeypatch.setattr(wx_history, "rows", lambda *args: [row])

    output = wx_history.group_history(reader, group, 1, 6, hidden, now=60)
    assert "\u3010\u547d\u4e2d\u3011" in output and readable in output
    assert hidden not in output and "[\u6570\u5b57\u6807\u8bc6]" in output


@pytest.mark.asyncio
async def test_emoticon_fake_ip_only_for_fixed_qpic_hosts(monkeypatch):
    from aiohttp.resolver import ThreadedResolver
    from wx_media import _EmoticonResolver

    async def fake_dns(*_):
        return [{"host": address} for address in ("198.18.1.1", "127.0.0.1", "198.20.1.1", "224.0.0.1")]

    monkeypatch.setattr(ThreadedResolver, "resolve", fake_dns)
    resolver = _EmoticonResolver()
    try:
        allowed = await resolver.resolve("emoji.qpic.cn")
        assert [record["host"] for record in allowed] == ["198.18.1.1", "198.20.1.1"]
        for host in ("example.org", "emoji.qpic.cn.example.org", "unlisted.qpic.cn"):
            assert await resolver.resolve(host) == [{"host": "198.20.1.1"}]
    finally:
        await resolver.close()


@pytest.mark.parametrize("cls,expected", [("Qt611QWindowIcon", True), ("Qt611QWindow", False),
                                          ("QtQQWindowIcon", False), ("Qt611QWindowIconShadow", False)])
def test_restored_window_class_accepts_only_qt_icon_variants(cls, expected):
    from types import SimpleNamespace

    window = SimpleNamespace(ProcessId=2, Name="fixture-title", AutomationId="", ClassName=cls)
    assert wx_sender.check_restored((12, window, False), (12, 2), "fixture-title") is expected
    assert not wx_sender.check_restored((12, window, False), (12, 3), "fixture-title")
    assert not wx_sender.check_restored((12, window, False), (12, 2), "other-title")
