"""Offline regressions for delivery, recovery, and large video conversion."""
import asyncio
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bridge
import wx_desktop as desktop
import wx_media as media
import wx_sender as sender
from id_map import IdMap
from wx_reader import Reader
from wx_voice import VoiceGateDeferred
from .bridge_fixtures import peer_key, send_request
from .test_wechat_bridge import CONFIG, GROUP, OWNER


@pytest.mark.parametrize("kind,code", [("image", 3 | (4 << 32)), ("text", 1), ("video", 43), ("gif", 47), ("video", 49), ("video", (6 << 32) | 49),
                                       ("file", 49 | (6 << 32))])
def test_confirmation_requires_new_own_row_in_right_chat(tmp_path, monkeypatch, kind, code, caplog):
    shard = "message/message_0.db"
    reader = SimpleNamespace(root=tmp_path, keys={shard: ""}, shards=lambda: [shard, "message/message_1.db"], config=CONFIG)
    chat = desktop.message_table(GROUP)
    other = desktop.message_table("other")
    now = [0]
    monkeypatch.setattr(sender, "time", SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda dt: now.__setitem__(0, now[0] + dt)))
    with closing(sqlite3.connect(":memory:")) as db:
        monkeypatch.setattr(desktop, "snapshot", lambda *_: nullcontext(db))
        monkeypatch.setattr(desktop, "fingerprint", lambda _: (db.total_changes, 0, 1, 1))
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.executemany("INSERT INTO Name2Id VALUES(?)", [(CONFIG["bot_wxid"],), ("other",)])
        for name in (chat, other):
            db.execute(f"CREATE TABLE {name}(local_id,local_type,real_sender_id,message_content,compress_content)")
        db.execute(f"INSERT INTO {chat} VALUES(1,?,1,NULL,NULL)", (code,))
        target, before = sender.send_anchor(SimpleNamespace(target=(reader, GROUP)))
        db.execute(f"INSERT INTO {other} VALUES(2,?,1,NULL,NULL)", (code,))
        db.execute(f"INSERT INTO {chat} VALUES(2,?,2,NULL,NULL)", (code,))
        db.execute(f"INSERT INTO {chat} VALUES(3,?,1,NULL,NULL)", ((57 << 32) | 49,))
        assert not sender.confirm_sent(target, kind, before)
        assert now[0] == pytest.approx(2.0 if kind == "text" else 5)
        if kind == "video":
            db.execute(f"INSERT INTO {chat} VALUES(4,49,1,?,NULL)",
                       ("<appmsg><type>6</type><title>unrelated.pdf</title></appmsg>",))
            assert not sender.confirm_sent(target, kind, before)
        body = "<appmsg><type>6</type><title>clip.mp4</title></appmsg>"
        digest = "a" * 32
        if kind in ("image", "gif"):
            tag = "img" if kind == "image" else "emoji"
            body = f'<msg><{tag} md5="{digest}"/></msg>'
            db.execute(f"INSERT INTO {chat} VALUES(4,?,1,?,NULL)", (code, body.replace(digest, "b"*32)))
            # A large image may be recompressed as JPEG, or have no digest yet.
            assert sender.confirm_sent(target, kind, before, expected_md5=digest)
            assert "md5_mismatch" in caplog.text
            db.execute(f"UPDATE {chat} SET message_content=NULL WHERE local_id=4")
            caplog.clear()
            assert sender.confirm_sent(target, kind, before, expected_md5=digest)
            assert "md5_mismatch" in caplog.text
            db.execute(f"DELETE FROM {chat} WHERE local_id=4")
        db.execute(f"INSERT INTO {chat} VALUES(5,?,1,?,NULL)", (code, body))
        assert sender.confirm_sent(target, kind, before, expected_md5=digest)
        if kind in ("image", "gif"):
            reader.shards = lambda: [shard, "message/message_1.db", "message/message_2.db"]
            report = {}
            assert not sender.confirm_sent(target, kind, before, expected_md5=digest, report=report)
            assert report["last_error"] == "shards_changed"


@pytest.mark.asyncio
async def test_abandoned_worker_cannot_submit_or_clear_replacement(tmp_path):
    channel = sender.Sender(tmp_path, 0)
    release = threading.Event()
    def hung(active):
        release.wait(3)
        return active.submitting()
    try:
        with pytest.raises(TimeoutError):
            await channel.run_worker(hung, time.monotonic()+3, timeout=0.05)
        old = channel.pending
        assert channel.worker_busy()
        channel.pending_until = 0
        assert not channel.worker_busy()
        assert await channel.run_worker(lambda active: active.submitting(), time.monotonic()+3)
    finally:
        release.set()
    assert not await old


@pytest.mark.parametrize("cron", [False, True])
@pytest.mark.asyncio
async def test_quote_and_cron_use_normal_cold_recovery(tmp_path, monkeypatch, cron):
    worker = Mock(side_effect=[sender.WindowMissing("hidden"), True])
    channel = sender.Sender(tmp_path, 0, worker)
    channel.ensure_window = Mock(return_value=(11, 12))
    monkeypatch.setattr(desktop, "_keyboard_idle", lambda _: True)
    ids = IdMap(":memory:", CONFIG)
    with closing(ids.db):
        bot = bridge.Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), channel)
        bot.inbound[peer_key(bot, GROUP)] = time.monotonic()
        message = [{"type":"text", "data":{"text":"hello"}}]
        if not cron:
            message.insert(0, {"type":"reply", "data":{"id":"123"}})
        request = send_request(bot, GROUP, message, **({"wx_proactive_source":"cron"} if cron else {}))
        assert (await bot.send_action(request))["retcode"] == 0
        assert worker.call_count == 2 and worker.call_args.kwargs["restored"] == (11, 12)
        assert channel.ensure_window.call_args.kwargs["text_send"]


@pytest.mark.asyncio
async def test_voice_restores_same_hidden_target(tmp_path, monkeypatch):
    channel = sender.Sender(tmp_path, 0)
    channel.ensure_window = Mock(return_value=(11, 12))
    voice = Mock(side_effect=[sender.WindowMissing("hidden"), True])
    monkeypatch.setattr(desktop, "send_voice", voice)
    assert await channel.run_worker(channel.send_voice_with_recovery, time.monotonic()+3,
                                    None, GROUP, "test", "own", b"", {}, 30, 1)
    assert voice.call_args.kwargs["restored"] == (11, 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [True, False])
async def test_cron_voice_accepts_path_and_url_and_safe_fallback(tmp_path, monkeypatch, remote):
    wav = tmp_path / "example.wav"
    wav.write_bytes(b"RIFF0000WAVEdata")
    monkeypatch.setattr(media, "_download", lambda url: wav.read_bytes())
    ids = IdMap(":memory:", CONFIG)
    with closing(ids.db):
        channel = Mock(send=AsyncMock(return_value=True))
        bot = bridge.Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), channel)
        bot.deliver_voice = AsyncMock(side_effect=VoiceGateDeferred("input_active"))
        source = "https://example.org/a.wav" if remote else str(wav)
        request = send_request(bot, GROUP, [{"type":"record", "data":{"file":source}},
                                {"type":"text", "data":{"text":"fallback"}}], wx_proactive_source="cron")
        assert (await bot.send_action(request))["retcode"] == 0
        bot.deliver_voice.assert_awaited_once()
        channel.send.assert_awaited_once()
        assert channel.send.await_args.args[2] == "fallback"


def test_filename_and_expiration(tmp_path, monkeypatch):
    src = tmp_path / "会议 纪要.pdf"
    src.write_bytes(b"fixture")
    first, second = (media.materialize_attachment(src, "file", tmp_path)[0] for _ in range(2))
    assert first.name == second.name == src.name and first.parent != second.parent
    monkeypatch.setattr(media, "time", lambda: time.time()+3700)
    media.cleanup_media()
    assert not first.parent.exists() and not second.parent.exists() and src.is_file()


def test_friend_name_priority(tmp_path):
    ids = IdMap(":memory:", CONFIG)
    with closing(ids.db):
        reader = Reader(tmp_path, CONFIG)
        bot = bridge.Bridge(CONFIG, ids, reader, Mock())
        for nickname, remark, expected in [("", "", OWNER), ("", "alias", "alias"), ("nick", "alias", "nick")]:
            reader.nicknames[OWNER], reader.remarks[OWNER] = nickname, remark
            assert bot.query("get_friend_list", {}, None)[0]["nickname"] == expected


HEADER = b"\x00\x00\x00\x10ftypisom0000"


@pytest.mark.parametrize("timeout", [False, True])
def test_ffmpeg_complete_media_and_cleanup(tmp_path, monkeypatch, timeout):
    monkeypatch.setattr(media, "ffmpeg_executable", lambda: "fixture")
    source = tmp_path / "source.mp4"
    source.write_bytes(HEADER)
    def run(args, **kwargs):
        assert args[args.index("-i")+1] == str(source)
        if "-vf" not in args:
            return SimpleNamespace(stderr=b"Duration: 00:02:00.00")
        assert "-fs" not in args and kwargs["timeout"] >= 120
        assert "fps=15" in args[args.index("-vf")+1] and "0:a:0?" in args
        if timeout:
            raise subprocess.TimeoutExpired("fixture", 120)
        Path(args[-1]).write_bytes(HEADER)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess, "run", run)
    assert media._compact_mp4(source, tmp_path) == (None if timeout else HEADER)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.asyncio
async def test_late_native_and_file_share_transcode(tmp_path, monkeypatch):
    raw = HEADER + b"x" * (2 * 1024 * 1024)
    path = tmp_path / "msg/video/2026-01" / ("a"*32+".mp4")
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(media, "MAX_MP4_BYTES", 18)
    monkeypatch.setattr(media, "sleep", lambda _: path.write_bytes(raw))
    reads = []
    original = media.os.fdopen
    def observe(*args):
        stream = original(*args)
        read = stream.read
        def bounded(size=-1):
            reads.append(size)
            assert 0 < size <= 1024 * 1024
            return read(size)
        stream.read = bounded
        return stream
    monkeypatch.setattr(media.os, "fdopen", observe)
    main_thread = threading.get_ident()
    def convert(*args):
        assert threading.get_ident() != main_thread
        return HEADER
    compact = Mock(side_effect=convert)
    monkeypatch.setattr(media, "_compact_mp4", compact)
    native = dict(paths=[str(path)], size=len(raw), duration=12, cover=None)
    import hashlib
    from datetime import datetime
    file = dict(title="sample.mp4", md5=hashlib.md5(raw).hexdigest(), created=time.time(), size=len(raw))
    folder = tmp_path / "msg/file" / datetime.now().strftime("%Y-%m")
    folder.mkdir(parents=True)
    (folder / file["title"]).write_bytes(raw)
    first, second = await asyncio.gather(
        asyncio.to_thread(media.cache_pending_mp4, tmp_path, native, native_created=time.time()),
        asyncio.to_thread(media.cache_pending_mp4, tmp_path, file))
    assert first["duration"] == 12 and first["paths"] == second["paths"]
    compact.assert_called_once()
    assert reads.count(1024 * 1024) >= 6


def test_configuration_is_private_before_publish(tmp_path, monkeypatch):
    import configure
    import dashboard_auth
    import win32security as security
    monkeypatch.setattr(configure, "ROOT", tmp_path)
    monkeypatch.setattr(configure, "STATE", tmp_path / "data/state")
    (tmp_path / "config.example.json").write_text("{}")
    restrict = Mock(wraps=dashboard_auth.restrict_file)
    monkeypatch.setattr(dashboard_auth, "restrict_file", restrict)
    configure.configure("example-bot", "example-owner", 101, 202)
    restrict.assert_called_once()
    assert restrict.call_args.args[0] != tmp_path / "config.json"
    sd = security.GetFileSecurity(str(tmp_path / "config.json"), security.DACL_SECURITY_INFORMATION)
    assert sd.GetSecurityDescriptorDacl().GetAceCount() == 1


def test_same_editor_rules_for_qt_preflight_and_send(monkeypatch):
    window = Mock()
    monkeypatch.setattr(desktop.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(desktop, "find_group_window", lambda *a, **kw: (7, window, False))
    monkeypatch.setattr(desktop, "controls", lambda _: ([], []))
    assert desktop.media_ready(None, GROUP, "title", lambda: True)
    assert desktop._media_editor(window, False) == (None, None)
    assert desktop._media_editor(window, True)[1] == "editor_unavailable"


def test_failed_recovery_cools_for_ten_seconds(monkeypatch, tmp_path):
    channel = sender.Sender(tmp_path, 0)
    monkeypatch.setattr(desktop, "pc_is_truly_idle", lambda _: (True, "idle"))
    monkeypatch.setattr(sender, "reopen_chat", lambda *a, **kw: False)
    before = time.monotonic()
    assert not channel.ensure_window(tmp_path, GROUP, "title", lambda: True)
    assert before+10 <= channel.reopen_after[GROUP] <= time.monotonic()+10


def test_corrupt_cursor_does_not_return_partial_history():
    from wx_history import _query
    def broken():
        yield (1,)
        raise sqlite3.DatabaseError("corrupt")
    with pytest.raises(sqlite3.DatabaseError):
        list(_query(Mock(execute=Mock(return_value=broken())), "SELECT 1", ()))


def test_expired_transcode_not_started(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr(media, "ffmpeg_executable", lambda: "fixture")
    monkeypatch.setattr(subprocess, "run", run)
    assert media._compact_mp4(tmp_path / "unused", tmp_path, deadline=time.monotonic()-1) is None
    run.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_confirmation_accepts_slow_positive_read(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(sender, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    def slow(*args, **kwargs):
        clock[0] = 2.3
        return True
    monkeypatch.setattr(desktop, "_sent_state", slow)
    assert sender.confirm_sent((SimpleNamespace(config=CONFIG), GROUP), "text", {})


def test_missing_key_status_and_strict_recall(tmp_path, monkeypatch):
    import dashboard
    import status_exporter as exporter
    import wx_history
    reader = Reader(tmp_path, CONFIG)
    shard = "message/message_1.db"
    monkeypatch.setattr(reader, "shards", lambda: [shard])
    reader.poll()
    with pytest.raises(KeyError, match="missing shard key"):
        reader.other_shard_reference("other", "fixture", 1, False)
    with pytest.raises(KeyError, match="missing shard key"):
        wx_history._sources(reader)
    acl = tmp_path / "acl.db"
    with closing(sqlite3.connect(acl)) as db:
        db.execute("CREATE TABLE private_acl(short_id,wxid,status,nickname,remark)")
    for missing in (1, 0):
        status = exporter.StatusExporter.publish(None, acl, dict(owner_wxids={}, allowed_groups=[]),
            reader, dict(updated_at=10, media_idle_sec=30), lambda *_: ({}, {}), exporter.RecentAlerts())
        view = dashboard.DashboardState().status(status, time.monotonic())
        assert view["missing_key_count"] == missing
        assert view["receive_interrupted"] is bool(missing)
        reader.keys[shard] = ""
        reader.poll()


@pytest.mark.parametrize("kind", [43, (6 << 32) | 49])
def test_video_releases_chat_and_late_cache_is_queryable(tmp_path, monkeypatch, kind):
    from concurrent.futures import Future
    from .test_wechat_video_ingress import DIGEST, VIDEO_XML, USER
    import wx_reader
    now = int(time.time())
    clock = [10.]
    monkeypatch.setattr(wx_reader, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: now))
    reader = Reader(tmp_path, CONFIG)
    job = Future()
    monkeypatch.setattr(reader, "group_media", lambda *args, **kw: job)
    xml = VIDEO_XML if kind == 43 else (
        f"<appmsg><type>6</type><title>clip.mp4</title><md5>{DIGEST}</md5>"
        "<appattach><totallen>90000000</totallen></appattach></appmsg>")
    for i, code, body in [(1, kind, xml), (2, 1, "next")]:
        row = (i, i, i, code, now, USER, body, None, None, DIGEST.encode())
        assert reader._read_message(None, "fixture", GROUP, row, False, True, now) == ()
    assert len(reader.group_media_pending) == 2
    assert reader.poll()[0] == []
    clock[0] += 45
    rows, commit = reader.poll()
    assert len(rows) == 2 and rows[1].text == "next"
    commit()
    assert reader.poll()[0] == [] and not job.cancelled()
    ids = IdMap(":memory:", CONFIG)
    with closing(ids.db):
        bot = bridge.Bridge(CONFIG, ids, reader, Mock())
        event = bot.message(91, GROUP, USER, now, rows[0].text, wx_video=rows[0].video)
        bot.remember(event, GROUP, 1)
        assert "wx_video" not in bot.queried_message(event)
        clip = media.DATA / "tmp/inbound_media" / ("a"*64 + ".mp4")
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(HEADER)
        early = bot.message(90, GROUP, USER, now, "early", reply_svrid="1")
        job.set_result(dict(paths=[str(clip)], size=16))
        assert bot.queried_message(early)["wx_reply_video"] == job.result()
        assert bot.query_events("get_msg", dict(message_id=91))["message"][-1]["type"] == "video"
        reply = bot.message(92, GROUP, USER, now, "reply", reply_svrid="1")
        assert reply["wx_reply_video"] == job.result()
        bot.purge_recall(91)
        assert "wx_reply_video" not in bot.queried_message(early)


def test_video_stop_kills_and_reaps_child(monkeypatch):
    from unittest.mock import MagicMock
    stop = threading.Event()
    child = MagicMock()
    child.__enter__.return_value = child
    child.poll.return_value = None
    def communicate(**kwargs):
        if kwargs:
            stop.set()
            raise subprocess.TimeoutExpired("fixture", 0.5)
    child.communicate.side_effect = communicate
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: child)
    with pytest.raises(subprocess.TimeoutExpired):
        media._run_video(["fixture"], timeout=600, stop=stop)
    child.kill.assert_called_once()
    assert child.communicate.call_count == 2
