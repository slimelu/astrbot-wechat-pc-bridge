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
@pytest.mark.parametrize("null_hwnd", [None, 0])
def test_postmessage_refocus_at_null_foreground(postmessage_window, refocus_clock, monkeypatch, locked, null_hwnd):
    import wx_desktop

    desktop, stamp, send = postmessage_window
    now, _ = refocus_clock
    desktop.GetForegroundWindow.return_value = null_hwnd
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
        assert now[0] == pytest.approx(108.0)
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
    assert now[0] - started == pytest.approx(0.0 if activity == "fullscreen" else 8.0)
    assert 42 not in wx_sender._FOCUSED_HWNDS
    desktop.PostMessageW.assert_not_called()


def test_postmessage_focus_recovery_respects_deadline_after_preparation(postmessage_window, refocus_clock):
    desktop, stamp, send = postmessage_window
    now, _ = refocus_clock
    stamp.return_value = [1]

    def prepare():
        now[0] += 8.1
        return True

    with pytest.raises(wx_sender.SendDeferred) as deferred:
        send(target_ready=prepare)

    assert deferred.value.code == "input_busy"
    desktop.PostMessageW.assert_not_called()


def test_postmessage_focus_recovery_waits_for_quiet(postmessage_window, refocus_clock, monkeypatch):
    desktop, stamp, send = postmessage_window
    now, monitor = refocus_clock
    stamp.side_effect = [[1], [2]]
    monitor.last_action_mono = 100.0

    def sleep(seconds):
        now[0] += seconds
        if now[0] <= 102.01:
            monitor.last_action_mono = now[0]

    monkeypatch.setattr(wx_sender.time, "sleep", sleep)
    clicked_at = []

    def post(_, message, value, coordinates):
        if message == 0x0201:
            clicked_at.append(now[0])
        return True

    desktop.PostMessageW.side_effect = post
    assert send() is True
    assert len(clicked_at) == 1
    assert 105.0 <= clicked_at[0] <= 105.06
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
    monkeypatch.setattr(wx_history, "group_table", lambda *_: nullcontext((Mock(execute=lambda *_: ()), "test")))
    monkeypatch.setattr(wx_history, "rows", lambda *args: [row])

    output = wx_history.group_history(reader, group, 1, 6, hidden, now=60)
    assert "\u3010\u547d\u4e2d\u3011" in output and readable in output
    assert hidden not in output and "[\u6570\u5b57\u6807\u8bc6]" in output


@pytest.mark.asyncio
async def test_emoticon_fake_ip_only_for_fixed_cdn_hosts(monkeypatch):
    from aiohttp.resolver import ThreadedResolver
    from wx_media import _EmoticonResolver

    async def fake_dns(*_):
        return [{"host": address} for address in ("198.18.1.1", "127.0.0.1", "198.20.1.1", "224.0.0.1")]

    monkeypatch.setattr(ThreadedResolver, "resolve", fake_dns)
    resolver = _EmoticonResolver()
    try:
        for host in ("emoji.qpic.cn", "vweixinf.tc.qq.com", "wxapp.tc.qq.com"):
            allowed = await resolver.resolve(host)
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


@pytest.mark.parametrize("phase", ["before_edit", "after_edit", "before_rollback", "writing"])
def test_uia_rechecks_draft_after_guard(monkeypatch, tmp_path, phase, uia_target):
    value, button = uia_target
    import wx_desktop
    stamp = [1]
    monkeypatch.setattr(wx_desktop, "human_input_stamp", lambda **_: stamp[0])
    checks = 0

    def guard():
        nonlocal checks
        checks += 1
        if phase == "writing":
            if checks == 2:
                value.Value = "human"
                stamp[0] += 1
            return True
        if phase == "before_edit" or value.Value:
            if phase == "before_rollback":
                stamp[0] += 1
                return False
            value.Value = "human"
        return True

    with pytest.raises(wx_sender.SendFailure):
        wx_sender.send_uia(tmp_path, "sample", "title", "bot", guard)
    button.GetInvokePattern.return_value.Invoke.assert_not_called()
    assert value.Value == ("bot" if phase == "before_rollback" else "human")


@pytest.fixture
def uia_target(monkeypatch):
    from contextlib import nullcontext

    value = Mock(Value="", IsReadOnly=False)
    value.SetValue.side_effect = lambda text: setattr(value, "Value", text)
    edit = Mock(IsEnabled=True, IsOffscreen=False)
    edit.GetValuePattern.return_value = value
    button = Mock(IsEnabled=True, IsOffscreen=False)
    monkeypatch.setattr(wx_sender.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(wx_sender, "find_group_window", lambda *_: (12, object(), True))
    monkeypatch.setattr(wx_sender, "controls", lambda _: ([edit], [button]))
    monkeypatch.setattr(wx_sender.user32, "GetForegroundWindow", lambda: 12)
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: True)
    return value, button


@pytest.mark.parametrize("state", ["locked", "unconfirmed", "recent", "unlock", "new_input", "mouse", "click"])
def test_uia_background_input_policy(tmp_path, monkeypatch, uia_target, state):
    import wx_desktop as d
    value, button = uia_target
    tick, locked = [2000 if state == "recent" else 100], [state != "unconfirmed"]
    reading = [(object(), 1, 2) if state in {"mouse", "click"} else None]
    monkeypatch.setattr(wx_sender.user32, "GetForegroundWindow", lambda: 23)
    monkeypatch.setattr(d, "human_input_stamp", lambda **_: reading[0])
    monkeypatch.setattr(d, "_session_locked", lambda: locked[0])
    monkeypatch.setattr(d, "_raw_input_tick", lambda: (tick[0], True))
    monkeypatch.setattr(d.kernel, "GetTickCount", lambda: 4000)

    def guard():
        if value.Value:
            if state == "unlock":
                locked[0] = False
            if state == "new_input":
                tick[0] = 4000
            if state in {"mouse", "click"}:
                reading[0] = (reading[0][0], 3, 4 if state == "click" else 2)
        return True

    if state in {"locked", "mouse"}:
        assert wx_sender.send_uia(tmp_path, "sample", "title", "bot", guard)
        button.GetInvokePattern.return_value.Invoke.assert_called_once()
    else:
        with pytest.raises(wx_sender.SendFailure):
            wx_sender.send_uia(tmp_path, "sample", "title", "bot", guard)
        button.GetInvokePattern.return_value.Invoke.assert_not_called()
        assert value.Value == ("bot" if state in {"unlock", "new_input", "click"} else "")


def test_submit_guard_cannot_dispatch_after_takeover(postmessage_window, tmp_path, monkeypatch):
    import wx_desktop
    desktop, _, _ = postmessage_window
    stamp = [1]
    monkeypatch.setattr(wx_desktop, "human_input_stamp", lambda **_: stamp[0])
    wx_sender._FOCUSED_HWNDS[42] = 1

    def active():
        return True

    def submitting(ready):
        desktop.GetForegroundWindow.return_value = 42
        stamp[0] += 1
        wx_sender.observe_foreground()
        desktop.GetForegroundWindow.return_value = 24
        return ready()

    active.submitting = submitting
    assert not wx_sender.send_postmessage(tmp_path, 42, "AB", active)
    assert posted_messages(desktop) == POST_KEYS[:2]


@pytest.mark.asyncio
async def test_sender_never_recovers_a_dispatched_message_and_releases_task(monkeypatch, tmp_path):
    from time import monotonic

    def submit(*args, **kwargs):
        assert args[-1].submitting()
        raise wx_sender.WindowMissing("lost after submit")

    sender = wx_sender.Sender(tmp_path, 0, Mock(side_effect=submit))
    monkeypatch.setattr(sender, "ensure_window", Mock(return_value=True))
    await sender.send("chat", "title", "hello", monotonic() + 5)
    sender.ensure_window.assert_not_called()
    sender.worker.assert_called_once()
    assert sender.pending is None


@pytest.mark.asyncio
async def test_sender_expires_before_pacing_cannot_block_other_chats(tmp_path, monkeypatch):
    from time import monotonic
    from unittest.mock import AsyncMock

    sender = wx_sender.Sender(tmp_path, 60, Mock(return_value=True))
    sender.last["chat"] = monotonic()
    pause = AsyncMock()
    monkeypatch.setattr(wx_sender.asyncio, "sleep", pause)
    assert not await sender.send("chat", "title", "hello", monotonic() + 1)
    pause.assert_not_awaited()
    sender.worker.assert_not_called()


@pytest.fixture
def paste_target(monkeypatch):
    import wx_desktop as d

    api = Mock()
    api.GetForegroundWindow.return_value = 9
    api.GetClipboardSequenceNumber.return_value = 7
    stamp, keys = [1], []
    monkeypatch.setattr(d, "user32", api)
    monkeypatch.setattr(d, "human_input_stamp", lambda **_: stamp[0])
    monkeypatch.setattr(d, "pc_is_truly_idle", lambda *_: (True, "idle"))
    monkeypatch.setattr(d, "_notification_blocked", lambda: None)
    monkeypatch.setattr(d, "_keyboard_idle", lambda _: True)
    monkeypatch.setattr(d, "_snapshot_clipboard", lambda: [])
    monkeypatch.setattr(d, "_write_clipboard_items", Mock())
    monkeypatch.setattr(d, "sleep", Mock())
    monkeypatch.setattr(d, "_send_keys", lambda events, _: keys.append(events) or True)
    return d, stamp, keys


@pytest.mark.parametrize("expires", [False, True, "target_changed"])
def test_paste_takeover_before_enter_or_rollback(tmp_path, paste_target, expires):
    d, stamp, keys = paste_target
    allowed = True

    def valid():
        nonlocal allowed
        if keys and expires == "target_changed":
            allowed = False
        return True

    def active():
        if keys and expires != "target_changed":
            stamp[0] += 1
            return not expires
        return allowed

    assert not d._paste(9, Mock(), [tmp_path / "sample.png"], 0, active, target_valid=valid)[0]
    assert keys[0][0] == (0x11, 0)
    assert not any(key == 0x0D for events in keys for key, _ in events)
    if expires != "target_changed":
        assert len(keys) == 1


def test_monitor_shutdown_does_not_restart_from_stale_worker(monkeypatch, tmp_path):
    import wx_desktop as d

    monkeypatch.setattr(d, "DATA", tmp_path)
    monitor = d._InputMonitor()
    monkeypatch.setattr(d, "_INPUT_MONITOR", monitor)
    monkeypatch.setattr(d, "start_input_monitor", Mock())

    def stale():
        d._INPUT_MONITOR = None
        return False

    monkeypatch.setattr(monitor.thread, "is_alive", stale)
    assert not d._keyboard_idle(0)
    d.start_input_monitor.assert_not_called()


def test_monitor_invalidation_wins_over_inflight_publish(monkeypatch, tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import wx_desktop as d

    monkeypatch.setattr(d, "DATA", tmp_path)
    monkeypatch.setattr(d, "_desktop_locked", lambda: False)
    monitor = d._InputMonitor()
    monitor.monitor_ready = True
    writing, invalidating = Event(), Event()
    original = d.atomic_write

    def write(path, data):
        if json.loads(data)["updated_at"]:
            writing.set()
            assert invalidating.wait(2)
            # Give the invalidation a chance to finish if the two writers are not serialized.
            invalidated.wait(0.08)
        original(path, data)

    def invalidate():
        invalidating.set()
        monitor._invalidate_state(preserve_last=True)
        invalidated.set()

    invalidated = Event()
    monkeypatch.setattr(d, "atomic_write", write)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(monitor._publish)
        assert writing.wait(2)
        b = pool.submit(invalidate)
        a.result(timeout=2)
        b.result(timeout=2)
    assert json.loads(monitor.state_file.read_bytes())["updated_at"] == 0


def test_failed_thread_detach_still_detaches_foreground(monkeypatch):
    import wx_desktop as d

    api = Mock()
    api.GetForegroundWindow.return_value = 7
    api.SetForegroundWindow.return_value = False
    api.GetWindowThreadProcessId.side_effect = [17, 19]
    api.AttachThreadInput.side_effect = [True, True, OSError(), True]
    monkeypatch.setattr(d, "user32", api)
    monkeypatch.setattr(d.kernel, "GetCurrentThreadId", lambda: 15)
    monkeypatch.setattr(d, "_send_keys", Mock())
    with pytest.raises(OSError):
        d._activate_window(9, 7, lambda: True)
    assert api.AttachThreadInput.call_args.args == (15, 17, False)


def test_locked_emoticon_does_not_block_cache_eviction(monkeypatch, tmp_path):
    import os

    monkeypatch.setattr(wx_media, "DATA", tmp_path)
    monkeypatch.setattr(wx_media, "MAX_EMOTICON_FILES", 1)
    folder = tmp_path / "tmp/emoticons"
    folder.mkdir(parents=True)
    paths = [folder / f"emoticon_{i}.png" for i in range(3)]
    for i, path in enumerate(paths):
        path.write_bytes(b"img")
        os.utime(path, (100 + i, 100 + i))
    original = Path.unlink

    def locked(path, *args, **kwargs):
        if path == paths[0]:
            raise PermissionError()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    wx_media.cleanup_media()
    assert list(folder.iterdir()) == paths[:1]


def test_successful_atomic_write_needs_no_second_delete(tmp_path, monkeypatch):
    from wx_files import atomic_write

    monkeypatch.setattr(Path, "unlink", Mock(side_effect=AssertionError("deleted after move")))
    target = tmp_path / "status"
    atomic_write(target, b"value")
    assert target.read_bytes() == b"value"


def test_split_long_prose_preserves_urls_and_unicode_boundaries():
    from onebot_text import split_wechat_text

    url = "https://example.org/" + "x" * 320
    text = ("👋 welcome. " + "节" * 103 + "\n" + url + "\n\n") * 180
    parts = split_wechat_text(text, limit=127)
    assert "".join(parts) == text.strip()
    assert sum(part.count(url) for part in parts) == 180
    assert all(len(part) <= 127 or url in part for part in parts)


def test_restart_manager_bounds_repeated_resize_and_ends_session(monkeypatch):
    api = Mock()
    api.RmStartSession.return_value = api.RmRegisterResources.return_value = 0

    def growing(session, needed, *args):
        needed._obj.value += 1
        assert needed._obj.value <= 4
        return 234

    api.RmGetList.side_effect = growing
    monkeypatch.setattr(wx_sender.c, "WinDLL", lambda _: api)
    with pytest.raises(OSError, match="RmGetList"):
        wx_sender._restart_manager_pids(["test.db"])
    api.RmEndSession.assert_called_once()


def test_uia_does_not_commit_before_potentially_blocking_draft_check(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import wx_desktop

    allowed = True

    class Value:
        IsReadOnly = False
        text = ""

        @property
        def Value(self):
            nonlocal allowed
            if self.text:
                allowed = False  # The worker timed out during this COM round trip.
            return self.text

        def SetValue(self, text):
            self.text = text

    value = Value()
    edit = Mock(IsEnabled=True, IsOffscreen=False)
    edit.GetValuePattern.return_value = value
    button = Mock(IsEnabled=True, IsOffscreen=False)
    monkeypatch.setattr(wx_sender.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(wx_sender, "find_group_window", lambda *_: (1, object(), True))
    monkeypatch.setattr(wx_sender, "controls", lambda _: ([edit], [button]))
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: True)
    monkeypatch.setattr(wx_desktop, "human_input_stamp", lambda **_: 1)
    committed = []

    def active():
        return allowed

    def submit(ready):
        if not allowed or not ready():
            return False
        committed.append(True)
        return True

    active.submitting = submit
    with pytest.raises(wx_sender.SendFailure):
        wx_sender.send_uia(tmp_path, "sample", "title", "bot", active)
    assert not committed
    button.GetInvokePattern.return_value.Invoke.assert_not_called()


def test_emoticon_dns_slots_outlive_cancelled_download_loops(monkeypatch):
    from threading import BoundedSemaphore, Event

    slot, unblock = BoundedSemaphore(1), Event()
    monkeypatch.setattr(wx_media, "_dns_slots", slot)
    stalled = wx_media._DownloadExecutor(max_workers=1)
    future = stalled.submit(unblock.wait, 3)
    stalled.shutdown(wait=False)
    with wx_media._DownloadExecutor(max_workers=1) as next_loop:
        try:
            with pytest.raises(OSError):
                next_loop.submit(int)
        finally:
            unblock.set()
            stalled.shutdown()
        assert future.result()
        assert next_loop.submit(int).result(1) == 0


@pytest.mark.parametrize("stage", ["before", "after", "focus", "takeover"])
def test_image_paste_safely_handles_focus_and_observation(tmp_path, monkeypatch, paste_target, stage):
    d, stamp, keys = paste_target
    edit = Mock(HasKeyboardFocus=stage != "focus")
    checks = 0
    monkeypatch.setattr(d, "_db_stamp", Mock(side_effect=[[], OSError()] if stage == "after" else OSError()))

    def valid():
        nonlocal checks
        checks += 1
        if stage == "takeover" and checks == 2:
            stamp[0] += 1
        return True

    result = d._paste(9, edit, [tmp_path / "fixture.png"], 0, lambda: True, root=tmp_path, target_valid=valid)
    if stage in ("before", "after"):
        assert result == (True, "sent")
        assert sum(key == 0x0D and flags == 0 for events in keys for key, flags in events) == 1
    else:
        assert not result[0] and not keys
        if stage == "takeover":
            edit.SetFocus.assert_not_called()


def test_monitored_input_recovers_dead_thread_for_background_text(monkeypatch):
    import wx_desktop as d

    dead = SimpleNamespace(thread=Mock(), monitor_ready=False)
    dead.thread.is_alive.return_value = False
    alive = SimpleNamespace(thread=Mock(), monitor_ready=True, last_human_mono=3, last_action_mono=2)
    monkeypatch.setattr(d, "_INPUT_MONITOR", dead)
    restart = Mock(side_effect=lambda: setattr(d, "_INPUT_MONITOR", alive))
    monkeypatch.setattr(d, "start_input_monitor", restart)
    assert d.human_input_stamp(monitored=True) == (alive, 3, 2)
    restart.assert_called_once()


def test_clipboard_snapshot_caps_total_bytes_across_formats(monkeypatch):
    import ctypes
    import wx_desktop as d

    sample = ctypes.create_string_buffer(b"small")
    api, kernel = Mock(), Mock()
    api.EnumClipboardFormats.side_effect = [13, 1, 0]
    kernel.GlobalLock.return_value = ctypes.addressof(sample)
    kernel.GlobalSize.return_value = 5
    monkeypatch.setattr(d, "user32", api)
    monkeypatch.setattr(d, "kernel", kernel)
    monkeypatch.setattr(d, "MAX_CLIPBOARD_BYTES", 8)
    assert d._snapshot_clipboard() is None
    assert kernel.GlobalUnlock.call_count == 2
    api.EmptyClipboard.assert_not_called()


def test_controls_read_uia_type_once_and_ignore_foreign_process(monkeypatch):
    from unittest.mock import PropertyMock

    root, edit, button, foreign = [Mock(ProcessId=pid) for pid in (3, 3, 3, 4)]
    edit.AutomationId = "chat_input_field"
    button.Name = "发送"
    edit_type = PropertyMock(return_value="EditControl")
    button_type = PropertyMock(return_value="ButtonControl")
    type(edit).ControlTypeName = edit_type
    type(button).ControlTypeName = button_type
    type(foreign).ControlTypeName = PropertyMock(side_effect=AssertionError("foreign process"))
    monkeypatch.setattr(wx_sender.auto, "WalkControl", lambda _: [(n, 1) for n in (foreign, edit, button)])
    assert wx_sender.controls(root) == ([edit], [button])
    edit_type.assert_called_once()
    button_type.assert_called_once()


@pytest.mark.parametrize("sequence", [0, 8])
@pytest.mark.parametrize("allowed", [False, True])
def test_clipboard_replaced_after_paste_never_sends_or_deletes(tmp_path, paste_target, allowed, sequence):
    d, _, keys = paste_target
    d.user32.GetClipboardSequenceNumber.side_effect = lambda: sequence if keys else 7
    result = d._paste(9, Mock(), [tmp_path / "sample.png"], 0, lambda: allowed or not keys)
    assert result == (False, "clipboard_changed")
    assert len(keys) == 1 and keys[0][0] == (0x11, 0)
    d._write_clipboard_items.assert_called_once()


@pytest.mark.asyncio
async def test_uia_final_takeover_does_not_mark_submit_before_rollback(tmp_path, monkeypatch, uia_target):
    import time
    import wx_desktop as d

    value, button = uia_target
    stamp = [1]
    after_edit = 0
    monkeypatch.setattr(d, "human_input_stamp", lambda **_: stamp[0])

    def guard():
        nonlocal after_edit
        if value.Value:
            after_edit += 1
            if after_edit > 1:
                stamp[0] += 1
        return True

    def worker(active):
        with pytest.raises(wx_sender.SendFailure):
            wx_sender.send_uia(tmp_path, "sample", "title", "bot", active)
        return active.submitted.is_set()

    sender = wx_sender.Sender(tmp_path, 0)
    assert not await sender.run_worker(worker, time.monotonic() + 3, guard=guard)
    button.GetInvokePattern.return_value.Invoke.assert_not_called()
    assert value.Value == "bot"


@pytest.mark.asyncio
async def test_rejected_return_clears_submission_before_rollback(postmessage_window, tmp_path):
    from time import monotonic

    desktop, _, _ = postmessage_window
    wx_sender._FOCUSED_HWNDS[42] = None
    sender = wx_sender.Sender(tmp_path, 0)

    def worker(active):
        def post(_, msg, key, param):
            if (msg, key) == (0x0100, 13):
                assert active.submitted.is_set()
                return False
            if key == 8:
                assert not active.submitted.is_set()
            return True

        desktop.PostMessageW.side_effect = post
        with pytest.raises(wx_sender.SendFailure):
            wx_sender.send_postmessage(tmp_path, 42, "AB", active)
        return active.submitted.is_set()

    assert not await sender.run_worker(worker, monotonic() + 3)
    assert posted_messages(desktop) == POST_KEYS[:3] + [(0x0100, 8), (0x0101, 8)] * 2

@pytest.mark.parametrize("foreground,above,restored,expected", [
    (9, 7, True, 7), (9, None, False, 1), (9, 7, False, 7), (22, 7, False, None),
])
def test_media_restore_preserves_z_order_and_user_takeover(monkeypatch, foreground, above, restored, expected):
    import wx_desktop as d

    api = Mock()
    api.GetForegroundWindow.return_value = foreground
    api.IsIconic.return_value = False

    def activate(hwnd):
        if restored:
            api.GetForegroundWindow.return_value = hwnd
        return restored

    api.SetForegroundWindow.side_effect = activate
    monkeypatch.setattr(d, "user32", api)
    d._restore_window(9, 5, above, lambda: True, lambda: True)
    api.SendInput.assert_not_called()
    if expected is None:
        api.SetForegroundWindow.assert_not_called()
        api.SetWindowPos.assert_not_called()
    else:
        api.SetForegroundWindow.assert_called_once_with(5)
        api.SetWindowPos.assert_called_once_with(9, expected, 0, 0, 0, 0, 0x13)


@pytest.mark.parametrize("state,locked,expected", [
    (1, False, None), (1, True, "screen_locked"), (5, True, "screen_locked"),
    (2, False, "fullscreen_window"), (3, False, "fullscreen_d3d"),
])
def test_notification_state_does_not_infer_session_lock(monkeypatch, state, locked, expected):
    import wx_desktop as d

    def query(result):
        result._obj.value = state
        return 0

    monkeypatch.setattr(d.c.windll.shell32, "SHQueryUserNotificationState", query)
    monkeypatch.setattr(d, "_session_locked", lambda: locked)
    assert d._notification_blocked() == expected
    assert d._desktop_locked() is locked


def test_maximized_caption_and_borderless_fullscreen(monkeypatch):
    import wx_desktop as d

    api = Mock()
    api.GetForegroundWindow.return_value = 7

    def bounds(_hwnd, result):
        area = result._obj
        screen = getattr(area, "monitor", area)
        screen.left, screen.right, screen.bottom = -1920, 0, 1080
        return True

    api.GetMonitorInfoW.side_effect = api.GetWindowRect.side_effect = bounds
    monkeypatch.setattr(d, "user32", api)
    api.GetWindowLongW.return_value = 0x00C00000
    assert d._foreground_blocked(None) is None
    api.GetWindowLongW.return_value = 0
    assert d._foreground_blocked(None) == "fullscreen_window"
    assert d._foreground_blocked(7) is None


def test_stale_uia_enumeration_is_window_missing(monkeypatch, tmp_path):
    a = wx_sender
    failure = a.COMError(-1, "gone", None)
    monkeypatch.setattr(a.auto, "WalkControl", Mock(side_effect=failure))
    with pytest.raises(a.WindowMissing):
        a.controls(Mock(ProcessId=1))
    monkeypatch.setattr(a, "account_pids", lambda _: ({1}, {1: 0}))
    monkeypatch.setattr(a, "_invalidate_account_pids", lambda _: False)
    monkeypatch.setattr(a, "_native_chat_windows", lambda *args, **kwargs: [])
    root = Mock()
    root.GetChildren.side_effect = [[], failure]
    monkeypatch.setattr(a.auto, "GetRootControl", lambda: root)
    with pytest.raises(a.WindowMissing) as caught:
        a.find_group_window(tmp_path, "sample", "fixture")
    assert not caught.value.unavailable


def test_probe_masks_each_window_name_and_ids(monkeypatch, capsys):
    import probe_uia as probe

    assert probe.redact(None) == ""
    monkeypatch.setattr(probe, "user32", Mock(IsIconic=Mock(return_value=False)))
    node = SimpleNamespace(Name="unrelated title", AutomationId="ChatSingleWindow:10000001@chatroom",
                           ClassName="sample wxid_example_123", IsOffscreen=False)
    probe.show("test", node, 1, 2, "sample")
    out = capsys.readouterr().out
    assert all(secret not in out for secret in ("unrelated title", "sample", "10000001", "123", "chatroom", "wxid_example_123"))


def test_restricted_cursor_defers_without_reporting_sensor_failure(postmessage_window, refocus_clock, monkeypatch):
    import wx_desktop as d

    desktop, stamp, send = postmessage_window
    _, monitor = refocus_clock
    monitor.monitor_ready = False
    wx_sender._FOCUSED_HWNDS[42] = None
    monkeypatch.setattr(wx_sender, "_idle_for_post", lambda _: not stamp.called)
    with pytest.raises(wx_sender.SendDeferred) as caught:
        send()
    assert caught.value.code == "input_busy"
    desktop.PostMessageW.assert_not_called()


@pytest.mark.parametrize("text,threshold", [(True, 3.0), (False, 120.0)])
def test_reopen_checks_media_gate_only_once_for_media(monkeypatch, tmp_path, text, threshold):
    from contextlib import nullcontext
    import wx_desktop as d

    a = wx_sender
    api = Mock()
    api.GetForegroundWindow.return_value = 5
    monkeypatch.setattr(a, "user32", api)
    monkeypatch.setattr(a.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(a, "account_pids", lambda _: ({1}, {1: 0}))
    monkeypatch.setattr(a, "_matching_restorable_windows", lambda *_: [(7, 1)])
    monkeypatch.setattr(a, "window_matches", lambda *_: True)
    monkeypatch.setattr(a, "_fullscreen_busy", lambda *_: False)
    monkeypatch.setattr(a, "_scan_group_window", lambda *_: (7, Mock(ProcessId=1, Name="sample"), True))
    monkeypatch.setattr(d, "_keyboard_idle", Mock(return_value=True))
    monkeypatch.setattr(d, "pc_is_truly_idle", Mock(return_value=(True, "idle")))
    sender = a.Sender(tmp_path, 0, media_idle_sec=120)
    assert sender.ensure_window(tmp_path, "chat", "sample", lambda: True, text_send=text) == (7, 1)
    assert d.pc_is_truly_idle.call_count == int(not text)
    assert {call.args[0] for call in d._keyboard_idle.call_args_list} == {threshold}
