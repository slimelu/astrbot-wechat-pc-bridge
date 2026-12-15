import asyncio
from contextlib import closing, nullcontext
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bridge import Bridge
from id_map import IdMap
import wx_desktop
from wx_crypto.message_content import Payloads, xml_node
from wx_reader import MessageRow, Reader
from wx_sender import SendDeferred, SendFailure, Sender, WindowMissing

from .bridge_fixtures import peer_key, send_request
from .test_wechat_bridge import CONFIG, GROUP, USER, add, fixture


def test_cursor_survives_restart_and_reads_old_timestamp(tmp_path, monkeypatch):
    shard = "message/message_0.db"
    marker = tmp_path / shard
    marker.parent.mkdir()
    marker.touch()
    cursor = tmp_path / "cursor.json"
    with closing(fixture(sqlite3.connect(":memory:"))) as db:
        monkeypatch.setattr("wx_reader.snapshot", lambda *_: nullcontext(db))
        reader = Reader(tmp_path, CONFIG, cursor_path=cursor)
        add(db, 1, "history")
        rows, commit = reader.poll()
        assert not rows
        commit()
        add(db, 2, "same-second")
        add(db, 3, "late row", age=3600)
        restarted = Reader(tmp_path, CONFIG, cursor_path=cursor)
        assert restarted.points[shard, GROUP] == (1, 100)
        rows, commit = restarted.poll()
        assert {row.text for row in rows} == {"same-second", "late row"}
        commit()
        assert Reader(tmp_path, CONFIG, cursor_path=cursor).points[shard, GROUP] == (3, 300)


def test_xml_root_is_parsed_once_per_field_and_rejects_spaced_doctype(monkeypatch):
    import wx_crypto.message_content as content

    parse = Mock(wraps=content.ET.fromstring)
    monkeypatch.setattr(content.ET, "fromstring", parse)
    fields = Payloads("<msg><appmsg/><img/></msg>")
    assert fields.node("appmsg") is not None
    assert fields.node("img") is not None
    parse.assert_called_once()
    assert xml_node("<!   DOCTYPE msg><msg/>", "msg") is None
    assert parse.call_count == 2
    assert xml_node("<!DOCTYPE msg><msg/>", "msg") is None
    assert xml_node("<msg><![CDATA[<!DOCTYPE msg>]]></msg>", "msg").text == "<!DOCTYPE msg>"


@pytest.mark.asyncio
async def test_text_sender_recovers_minimized_window_through_normal_entry(monkeypatch, tmp_path):
    worker = Mock(side_effect=[WindowMissing("fixture"), True])
    sender = Sender(tmp_path, 0, worker)
    sender.ensure_window = Mock(return_value=(12, 34))
    monkeypatch.setattr(wx_desktop, "_keyboard_idle", lambda _: True)
    import time

    assert await sender.send(GROUP, "fixture", "text", time.monotonic() + 5)
    assert worker.call_count == 2
    assert worker.call_args.kwargs["restored"] == (12, 34)


@pytest.mark.parametrize("hwnd,valid,minimized,kind,expected", [
    (0, False, False, "", False),
    (7, False, False, "", False),
    (7, True, True, "", False),
    (7, True, False, "Progman", False),
    (7, True, False, "WorkerW", False),
    (7, True, False, "Shell_TrayWnd", False),
    (7, True, False, "EditorWindow", True),
])
def test_restore_ignores_unrestorable_foreground(hwnd, valid, minimized, kind, expected):
    def class_name(_hwnd, buffer, _length):
        buffer.value = kind
        return len(kind)

    desktop = Mock(IsWindow=Mock(return_value=valid), IsIconic=Mock(return_value=minimized),
                   GetClassNameW=Mock(side_effect=class_name))
    assert wx_desktop.restorable_foreground(desktop, hwnd) is expected


def test_denied_restore_does_not_attach_or_inject(monkeypatch):
    desktop = Mock(GetForegroundWindow=Mock(return_value=9), SetForegroundWindow=Mock(return_value=False))
    monkeypatch.setattr(wx_desktop, "user32", desktop)
    keys = Mock()
    monkeypatch.setattr(wx_desktop, "_send_keys", keys)
    assert not wx_desktop._activate_window(7, 9, lambda: True, restoring=True)
    desktop.AttachThreadInput.assert_not_called()
    keys.assert_not_called()


@pytest.mark.asyncio
async def test_voice_decode_does_not_delay_next_text(monkeypatch, tmp_path):
    config = {**CONFIG, "poll_interval_sec": 0.001}
    reader = Reader(tmp_path, config)
    ids = IdMap(":memory:", config)
    marker = asyncio.Event()
    commit = asyncio.Event()
    rows = [MessageRow("voice", GROUP, USER, 10, "[语音消息]", attachment={"type": "voice", "server": 1}),
            MessageRow("text", GROUP, USER, 11, "later")]
    reader.poll = Mock(return_value=(rows, commit.set))
    bridge = Bridge(config, ids, reader, Mock())
    events = asyncio.Queue()
    bridge.ws = SimpleNamespace(closed=False, send_json=events.put)

    async def decode(*_):
        await marker.wait()
        return tmp_path / "voice.wav"

    monkeypatch.setattr(bridge, "decode_voice", decode)
    monkeypatch.setattr("wx_media.cleanup_media", Mock())
    task = asyncio.create_task(bridge.poll())
    try:
        assert (await asyncio.wait_for(events.get(), 1))["raw_message"] == "later"
        assert not commit.is_set()
        marker.set()
        voice = await asyncio.wait_for(events.get(), 1)
        assert voice["message"][-1] == {"type": "record", "data": {"file": (tmp_path / "voice.wav").as_uri()}}
        await asyncio.wait_for(commit.wait(), 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        ids.db.close()


def test_recall_purges_preexisting_quote_alias_and_blocks_reconstruction(tmp_path):
    ids = IdMap(":memory:", CONFIG)
    with closing(ids.db):
        bridge = Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), Mock())
        media = {"paths": [], "duration": 12}
        meta = USER, 1, "old video", media
        first_quote = bridge.message(100, GROUP, USER, 2, "question", reply_svrid="5", quote_meta=meta)
        ghost_id = int(first_quote["message"][0]["data"]["id"])
        bridge.remember(first_quote)
        bridge.remember(bridge.message(101, GROUP, USER, 1, "original", wx_video=media), GROUP, 5)
        bridge.purge_recall(101, (GROUP, "5"))
        assert ghost_id not in bridge.cache
        assert "wx_reply_video" not in first_quote
        latest = bridge.message(102, GROUP, USER, 3, "question again", reply_svrid="5", quote_meta=meta)
        assert "wx_reply_video" not in latest
        assert bridge.cache.keys() == {100}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,message", [
    (SendDeferred("fixture busy", "input_busy"), "wechat desktop deferred: input_busy"),
    (WindowMissing("fixture missing", unavailable=True), "wechat desktop deferred: window_missing"),
    (WindowMissing("fixture ambiguity"), "delivery failed"),
    (SendFailure("fixture partial input"), "delivery failed"),
])
async def test_onebot_only_marks_known_preflight_deferrals(tmp_path, failure, message):
    config = {**CONFIG, "coalesce_window_sec": 0}
    ids = IdMap(":memory:", config)
    worker = Mock(side_effect=[failure, SendFailure("fixture failure")])
    sender = Sender(tmp_path, 0, worker)
    sender.ensure_window = Mock(return_value=False)
    with closing(ids.db):
        bridge = Bridge(config, ids, Reader(tmp_path, config), sender)
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        request = send_request(bridge, GROUP, "fixture outgoing", echo=1)
        result = await bridge.send_action(request)
        assert (result["retcode"], result["message"], result["data"]) == (1500, message, {})
        assert sender.consecutive_send_failures == int(message == "delivery failed")
        assert (await bridge.send_action(request))["message"] == "delivery failed"
        assert worker.call_count == 2


@pytest.mark.asyncio
async def test_window_recovery_exception_stays_a_failure(tmp_path, monkeypatch):
    sender = Sender(tmp_path, 0, Mock(side_effect=WindowMissing("fixture", unavailable=True)))
    monkeypatch.setattr(wx_desktop, "pc_is_truly_idle", Mock(return_value=(True, "idle")))
    monkeypatch.setattr(wx_desktop, "_keyboard_idle", lambda _: True)
    monkeypatch.setattr("wx_sender._fullscreen_busy", lambda: False)
    monkeypatch.setattr("wx_sender.reopen_chat", Mock(side_effect=OSError("fixture failed")))

    assert not await sender.send(GROUP, "fixture", "text", time.monotonic() + 5)
    assert sender.last_deferral is None
    assert sender.consecutive_send_failures == 1
