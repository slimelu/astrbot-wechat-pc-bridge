from datetime import datetime
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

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
    monkeypatch.setattr(wx_sender.user32, "GetClientRect", client_rect)
    monkeypatch.setattr(wx_sender.user32, "GetDpiForWindow", lambda _: 96)
    monkeypatch.setattr(wx_sender.user32, "SetThreadDpiAwarenessContext", lambda _: None)
    monkeypatch.setattr(wx_sender.user32, "PostMessageW", post)
    monkeypatch.setattr(wx_sender.time, "sleep", lambda _: None)
    with pytest.raises(wx_sender.SendFailure):
        wx_sender.send_postmessage(tmp_path, 42, "AB", lambda: True)
    assert [value for message, value in posted if message == 0x0102] == [ord("A")]
    assert all(message != 0x0100 for message, _ in posted)
