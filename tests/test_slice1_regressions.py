"""Offline tests for the bridge protocol, local snapshots and console."""
import asyncio
from concurrent.futures import Future
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import time
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
import pytest
import zstandard

import bridge as core
import dashboard_config
import dashboard_data
from dashboard import dashboard_app
from dashboard_auth import load_token
from onebot_protocol import delivery_plan, segments, send_target
from onebot_text import redact_links, sanitize_outbound
import runtime
from status_exporter import RecentAlerts, StatusExporter
from wx_crypto.mention_metadata import parse_source_mentions
from wx_crypto.message_content import strip_sender_prefix
from wx_document import find_document
from wx_files import atomic_write
import wx_media
import wx_reader
from .bridge_fixtures import peer_key, send_request
from .test_console import HEADERS, model
from .test_image_ingress import bridge, picture
from .test_wechat_bridge import GROUP, USER


@pytest.mark.parametrize("chat", [GROUP, USER])
def test_inline_history_during_report_is_scoped_and_detached(bridge, chat, monkeypatch, tmp_path):
    monkeypatch.setattr(wx_media, "DATA", tmp_path / "Test (x86)")
    path = wx_media.DATA / "tmp/inbound_media/one.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(picture())
    event = bridge.message(77, chat, USER, 1, "[合并转发：测试]\n甲：原图\n被截断的一行", forward_images={0: path})
    kind, ident = peer_key(bridge, chat)
    action = "get_group_msg_history" if chat == GROUP else "get_friend_msg_history"
    params = dict(group_id=ident if chat == GROUP else None, user_id=event["user_id"], count=None)
    with bridge.reporting(event):
        nodes = bridge.query_events("get_forward_msg", {"id": "77"})["messages"]
        assert nodes[-1]["data"]["content"] == segments("被截断的一行")
        history = bridge.query_events(action, dict(params, parse_mult_msg=True))
        part = history["messages"][0]["message"][-1]
        assert part["data"]["content"] == nodes
        assert "content" not in event["message"][-1]["data"]
        assert "content" not in bridge.query_events(action, params)["messages"][0]["message"][-1]["data"]
        for name in (path.as_uri(), path.as_posix(), str(path), path.as_uri().replace("%28x86%29", "(x86)")):
            assert bridge.query_events("get_image", dict(params, file=name))["file"] == str(path)
        with pytest.raises(KeyError):
            bridge.query_events("get_image", dict(params, file=path.name, group_id=123))
    assert not bridge.query_events(action, params)["messages"]


def test_private_stub_without_sender_belongs_to_peer(bridge):
    bridge.message(23, USER, USER, 1, "新消息", reply_svrid="42", quote_meta=("", 1, "正文"))
    stub, = bridge.cache.values()
    assert bridge.event_peer(stub) == peer_key(bridge, USER)


@pytest.mark.asyncio
async def test_multiple_bubbles_and_missing_reply_share_one_quota(bridge):
    bridge.sender.send = AsyncMock(return_value=True)
    bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
    for i, body in enumerate(("甲" * 2800, "乙" * 2800), 1):
        message = segments(body)
        if i == 1:
            message = segments("[CQ:reply,id=23][CQ:unrecognized,empty,]") + message
        receipt = await bridge.send_action(send_request(bridge, GROUP, message))
        assert receipt["retcode"] == 0
    assert len(bridge.sends) == 2 and bridge.sender.send.await_count > 2
    assert "".join(c.args[2] for c in bridge.sender.send.await_args_list) == "甲" * 2800 + "乙" * 2800


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", [True, False])
async def test_approved_voice_remembers_sent_event_and_ignores_sidecar(bridge, tmp_path, uri):
    bridge.c["allowed_private_wxids"] = []
    bridge.ids.db.execute("INSERT INTO private_acl(wxid,status,nickname,remark,updated_at) VALUES(?, 'approved','','',0)", (USER,))
    wav = tmp_path / "ordinary file.wav"
    wav.write_bytes(b"RIFF" + bytes(4) + b"WAVE" + bytes(64))
    side = wav.with_suffix(".wav.txt")
    side.write_text("fallback")
    key = peer_key(bridge, USER)
    bridge.inbound[key] = time.monotonic()
    bridge.pending_mentions[key] = 22
    bridge.deliver_voice = AsyncMock()
    request = send_request(bridge, USER, [{"type": "record", "data": {"file": wav.as_uri() if uri else str(wav)}}])
    result = await bridge.send_action(request)
    assert result["retcode"] == 0
    assert side.exists() and wav.exists() and key not in bridge.pending_mentions
    sent = bridge.event(result["data"]["message_id"])
    assert sent["post_type"] == "message_sent" and bridge.event_peer(sent) == key


@pytest.mark.parametrize("source", ["file://remote/example.wav", r"\\server\share\example.wav", "file:///D:/a.wav:bad.wav"])
def test_voice_rejects_nonlocal_and_streams(source):
    with pytest.raises(core.VoiceGateDeferred):
        core.voice_input(source)


@pytest.mark.parametrize("url", ["https://example.org/中文", "https://example.org/路径?q=例子",
                                 "https://mp.weixin.qq.com/中文?name=中文"])
def test_unicode_ticket_redaction(url):
    dirty = url + ("&" if "?" in url else "?") + "pass_ticket=fixture&exportkey=fixture"
    safe = url.split("?")[0] if "weixin.qq.com" in url else url
    assert redact_links(dirty, inbound=True) == safe
    assert sanitize_outbound(dirty + " a@example.org @人") == safe + " a@example.org ＠人"


def test_text_and_protocol_tolerate_nullable_parameters(bridge):
    assert send_target("send_msg", {"group_id": None, "message_type": None, "user_id": 7}) == ("private", 7)
    assert delivery_plan(segments("[CQ:face,,invalid,=]"), False) == segments("[表情]")
    code = "~~~\n@code\n~~~\n"
    assert sanitize_outbound(code + "a@example.org www.example.org/@c @人") == code + "a@example.org www.example.org/@c ＠人"
    url = "http://mp.weixin.qq.com/s?mid=22"
    assert redact_links(url + "&scene=4请阅读") == url + "请阅读"
    with pytest.raises(ValueError):
        bridge.ids.configure_groups({"a": 7, "b": 7}, check_only=True)


@pytest.mark.parametrize("old", [None, Path("expired")])
def test_expired_media_is_resubmitted(bridge, old):
    reader = bridge.reader
    job = Future()
    job.set_result(old)
    key = "image", GROUP, "source"
    reader.group_media_jobs[key] = job
    assert reader.group_media(key, lambda: "fresh") == "fresh"


def test_emoticon_rescue_before_cooldown(bridge, monkeypatch):
    digest = "f" * 32
    emoji = ET.fromstring(f'<emoji md5="{digest}"/>')
    load = Mock(side_effect=[None, "fresh"])
    monkeypatch.setattr(wx_reader, "cache_emoticon", load)
    reader = bridge.reader
    result = reader.cached_emoticon(emoji, rescue_until=time.monotonic() + 2)
    assert (result.result(3) if isinstance(result, Future) else result) == "fresh"
    assert digest not in reader.emoticon_retry


def test_forward_deadline_returns_first_picture_using_source_time(bridge, monkeypatch):
    item = ET.fromstring('<dataitem dataid="' + "a" * 32 + '"><srcMsgCreateTime>12</srcMsgCreateTime></dataitem>')
    clock = Mock(side_effect=[1, 2, 6])
    cache = Mock(side_effect=[None, Path("first")])
    monkeypatch.setattr(wx_reader, "media_keys", lambda: {})
    monkeypatch.setattr(wx_reader, "cache_image", cache)
    monkeypatch.setattr(wx_reader.time, "monotonic", clock)
    assert bridge.reader.forward_images("chat", 1, [(0, item), (1, item)], deadline=5) == {0: Path("first")}
    assert cache.call_args.args[3] == 12 and cache.call_args.kwargs["deadline"] == 5


def test_numbered_sibling_verified_by_content(tmp_path):
    folder = tmp_path / "msg/file" / time.strftime("%Y-%m")
    folder.mkdir(parents=True)
    (folder / "doc.txt").write_bytes(b"bad")
    for i in (1, 2):
        (folder / f"doc({i}).txt").write_bytes(b"yes")
    result = find_document(tmp_path, "doc.txt", time.time(), 3, hashlib.md5(b"yes").hexdigest())
    assert result.read_bytes() == b"yes"


def test_only_content_addressed_write_reuses_locked_destination(tmp_path, monkeypatch):
    path = tmp_path / "object"
    path.write_bytes(b"same")
    monkeypatch.setattr(Path, "replace", Mock(side_effect=PermissionError))
    atomic_write(path, b"same", content_addressed=True)
    with pytest.raises(PermissionError):
        atomic_write(path, b"changed")
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == b"same"


@pytest.mark.parametrize("mode,expected", [("RGB", "jpg"), ("RGBA", "png")])
def test_scaled_picture_respects_orientation_and_alpha(mode, expected, monkeypatch):
    data = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new(mode, (12, 7)).save(data, "PNG", exif=exif)
    monkeypatch.setattr(wx_media, "MAX_PIXELS", 80)
    raw, ext = wx_media._bounded_image(data.getvalue(), "png")
    with Image.open(BytesIO(raw)) as image:
        assert ext == expected and image.size == (7, 12)


def test_sender_prefix_and_mixed_mentions_in_large_window():
    assert strip_sender_prefix("注意:\n保留") == "注意:\n保留"
    xml = b"<msgsource><atuserlist>bot,bad!,a.b@openim,bot</atuserlist></msgsource>"
    compressor = zstandard.ZstdCompressor(write_content_size=False).compressobj()
    compressed = compressor.compress(xml) + compressor.flush()
    assert zstandard.get_frame_parameters(compressed).window_size > 65536
    assert parse_source_mentions(compressed) == ("bot", "a.b@openim")


def test_voice_waits_for_positive_server_id(bridge):
    now = int(time.time())
    row = (1, 1, 0, 34, now, USER, "<msg/>", None, "", None)
    read = bridge.reader._read_message
    assert read(None, "shard", GROUP, row, False, True, now) is None
    ready, = read(None, "shard", GROUP, (*row[:2], 11, *row[3:]), False, True, now)
    assert ready.attachment == {"type": "voice", "server": 11}


@pytest.mark.asyncio
async def test_dynamic_peer_windows_and_group_mapping(model, monkeypatch):
    b, path = model
    b.ids.db.execute("INSERT INTO private_acl(wxid,status,nickname,remark,updated_at) VALUES(?, 'approved','','',0)", (USER,))
    dashboard_config.save(b, path, dict(action="group", enable=True, peer=GROUP,
                                        revision=dashboard_config.revision(path.read_bytes())))
    before = b.ids.to_num("group", GROUP)
    windows = Mock(return_value={"items": []})
    monkeypatch.setattr(dashboard_data, "windows", windows)
    auth = {**HEADERS, "X-WeChatBridge-Token": load_token(runtime.DATA / "dashboard_token")}
    async with TestClient(TestServer(dashboard_app(b, int(HEADERS["Host"].split(":")[1])))) as client:
        result = await client.get("/api/whitelist", headers=auth)
        assert USER in {item["id"] for item in (await result.json())["items"]}
        assert (await client.post("/api/windows/refresh", headers=auth, json={})).status == 200
        assert USER in windows.call_args.args[0]["allowed_private_wxids"]
        result = await client.post("/api/whitelist/map", headers=auth, json={"id": GROUP, "onebot_id": "713", "revision": dashboard_config.revision(path.read_bytes())})
        assert "mapping" in (await result.json())["restart_required"]
        assert GROUP in b.c["allowed_groups"] and b.ids.to_num("group", GROUP) == before


def test_pause_masks_both_gates_on_disk(tmp_path):
    acl = tmp_path / "acl.db"
    with closing(sqlite3.connect(acl)) as db:
        db.execute("CREATE TABLE private_acl(short_id,wxid,status,nickname,remark)")
    path = tmp_path / "wechat-status.js"
    StatusExporter.publish(path, acl, {"owner_wxids": {}, "allowed_groups": []}, None,
                           {"updated_at": 2, "media_idle_sec": 30, "pause_remaining_sec": 15},
                           lambda *_: (dict(can_send_media=True, can_send_voice=True), {}), RecentAlerts())
    data = json.loads(path.read_text().split(" = ", 1)[1].rstrip(";\n"))
    assert not data["can_send_media"] and not data["can_send_voice"] and data["media_gate_reason"] == "manual_pause"


@pytest.mark.asyncio
async def test_system_worker_survives_one_failure(bridge):
    bridge.sender.send = AsyncMock(side_effect=[RuntimeError("fixture"), True])
    task = asyncio.create_task(bridge.system_delivery())
    try:
        for _ in range(2):
            bridge.enqueue_system(USER, "fixture")
        await asyncio.wait_for(bridge.system_queue.join(), 1)
        assert not task.done() and bridge.sender.send.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_independent_probes_can_overlap(bridge):
    from threading import Event
    start, release = Event(), Event()

    def slow():
        start.set()
        return release.wait(2)

    task = asyncio.create_task(bridge._probe(3, slow))
    try:
        assert await asyncio.to_thread(start.wait, 1)
        assert await bridge._probe(1, lambda: "ready") == "ready"
        with pytest.raises(TimeoutError):
            await bridge._probe(1, slow)
    finally:
        release.set()
        await task


def test_history_retries_then_raises_on_unavailable_shard(bridge, monkeypatch):
    from wx_crypto import reader_snapshot
    from wx_history import group_table
    from contextlib import nullcontext

    with closing(sqlite3.connect(":memory:")) as db:
        table = wx_reader.message_table(GROUP)
        db.execute(f"CREATE TABLE {table}(create_time)")
        read = Mock(side_effect=[PermissionError(), nullcontext(db), sqlite3.OperationalError(), PermissionError()])
        monkeypatch.setattr(reader_snapshot, "snapshot", read)
        with group_table(bridge.reader, GROUP, "shard", {}) as (actual, _):
            assert actual is db
        with pytest.raises(PermissionError), group_table(bridge.reader, GROUP, "shard", {}):
            pass
        assert read.call_count == 4


def test_log_summary_preserves_non_sensitive_diagnostics():
    assert dashboard_data.log_summary("图片缓存完成 variant=hd") == "高清图片已缓存"
    assert "example" not in dashboard_data.log_summary("access_token=example")
    assert "example" not in dashboard_data.log_summary("example@openim")


def test_configuration_and_backup_private_to_current_user(model):
    import win32api
    import win32security
    from dashboard_auth import restrict_file
    b, path = model
    restrict_file(path)
    dashboard_config.save(b, path, dict(action="settings", fields={"media_idle_sec": 77},
                                        revision=dashboard_config.revision(path.read_bytes())))
    for item in (path, path.with_suffix(".json.bak")):
        desc = win32security.GetNamedSecurityInfo(str(item), win32security.SE_FILE_OBJECT,
                                                  win32security.DACL_SECURITY_INFORMATION)
        assert desc.GetSecurityDescriptorControl()[0] & 0x1000
        acl = desc.GetSecurityDescriptorDacl()
        assert acl.GetAceCount() == 1
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
        try:
            assert acl.GetAce(0)[2] == win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            token.Close()


def test_nested_error_reasons_are_visible_but_redacted():
    failure = ExceptionGroup("outer", [OSError("readonly"), ValueError("token=example")])
    detail = runtime.error_detail(failure)
    assert "readonly" in detail and "ValueError" in detail and "example" not in detail


@pytest.mark.asyncio
async def test_read_worker_reports_unexpected_failure(bridge, monkeypatch):
    event = bridge.message(12, GROUP, USER, 1, "test")
    bridge.remember(event)
    monkeypatch.setattr(core, "group_history", Mock(side_effect=IndexError))
    await bridge.start_read(bridge.ws, "echo", event, GROUP)
    await bridge.read_tasks["history"]
    assert bridge.ws.send_json.await_args.args[0]["retcode"] == 1500
    bridge.read_workers["history"].shutdown()


@pytest.mark.asyncio
async def test_poll_resumes_after_transient_error(bridge, monkeypatch):
    monkeypatch.setattr(core, "observe_foreground", lambda: None)
    monkeypatch.setattr(core.wx_media, "cleanup_media", lambda: None)
    committed = asyncio.Event()
    monkeypatch.setattr(bridge.reader, "poll", Mock(side_effect=[RuntimeError(), ([], committed.set)]))
    task = asyncio.create_task(bridge.poll())
    try:
        await asyncio.wait_for(committed.wait(), 2)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_media_lifetime_distinguishes_inbound_and_outbound(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(wx_media, "DATA", tmp_path)
    inbound, outbound = [wx_media._cache_dir(name) / "image.png" for name in ("inbound_media", "outbound_media")]
    for item in (inbound, outbound):
        item.touch()
        os.utime(item, (time.time() - 7200,) * 2)
    wx_media.cleanup_media()
    assert inbound.exists() and not outbound.exists()


@pytest.mark.asyncio
async def test_very_late_voice_id_is_available_for_readback(bridge):
    now = int(time.time())
    data = (7, 1, 0, 34, now - 30, USER, "<msg/>", None, "", None)
    row, = bridge.reader._read_message(None, "shard", GROUP, data, False, True, now)
    assert await bridge._report_rows(bridge.ws, [row])
    mid = bridge.ws.send_json.await_args.args[0]["message_id"]
    late = row._replace(text=wx_reader.SERVER_ID, server_id=34, attachment=None)
    assert await bridge._report_rows(bridge.ws, [late])
    assert bridge.cache[mid]["_wx_attachment"]["server"] == 34
    assert bridge.ws.send_json.await_count == 1


def test_incomplete_wxgf_can_be_retried(bridge, monkeypatch, tmp_path):
    folder = tmp_path / "msg/attach/chat" / time.strftime("%Y-%m") / "Img"
    folder.mkdir(parents=True)
    digest = "b" * 32
    dat = folder / (digest + ".dat")
    dat.write_bytes(b"wxgfpartial")
    monkeypatch.setattr(wx_media, "ffmpeg_executable", lambda: "fixture")
    monkeypatch.setattr(wx_media, "_wxgf_png", Mock(side_effect=[None, picture()]))
    assert wx_media.cache_image(tmp_path, "chat", [digest], time.time(), {}, allow_thumb=False) is None
    dat.write_bytes(b"wxgfcomplete")
    assert wx_media.cache_image(tmp_path, "chat", [digest], time.time(), {}).is_file()
