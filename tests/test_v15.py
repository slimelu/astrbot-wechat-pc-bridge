from tests.bridge_fixtures import peer_key, send_request
import asyncio
from pathlib import Path
from io import BytesIO
from unittest.mock import AsyncMock, Mock

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image
import pytest
from .test_wechat_bridge import CONFIG, GROUP, OWNER, USER, add, fixture
from bridge import Bridge
from id_map import IdMap
from wx_reader import Reader
import wx_media
import wx_desktop
import wx_sender


def test_private_approval_and_remove(tmp_path):
    reader = Reader(tmp_path, CONFIG)
    ids = IdMap(':memory:', CONFIG)
    sender = Mock(send=AsyncMock(return_value=True))
    bridge = Bridge(CONFIG, ids, reader, sender)
    assert bridge.handle_local(USER, USER, 'hello')
    assert bridge.handle_local(USER, USER, 'second')
    assert bridge.system_queue.qsize() == 1
    asyncio.run(bridge.send_system(*bridge.system_queue.get_nowait()))
    assert bridge.handle_local(USER, USER, 'third')
    assert bridge.system_queue.empty()
    assert bridge.handle_local(GROUP, OWNER, '/wx批准 1')
    assert not bridge.handle_local(USER, USER, 'allowed')
    event = bridge.message(1, USER, USER, 1, 'allowed')
    assert event['message_type'] == 'private'
    assert event['sub_type'] == 'friend'
    assert 'group_id' not in event
    assert bridge.handle_local(OWNER, OWNER, '/wx移除 1')
    assert bridge.handle_local(USER, USER, 'pending again')
    assert bridge.handle_local('other_fixture', 'other_fixture', 'new contact')
    assert ids.db.execute("SELECT short_id FROM private_acl ORDER BY short_id").fetchall() == [(1,), (2,)]


def test_sticker_cache_clear_and_cbc(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_media, 'DATA', tmp_path)
    for n, encrypted in enumerate((False, True)):
        digest = f'{n:032x}'
        source = tmp_path / 'cache/2026-01/Emoticon' / digest[:2] / digest
        source.parent.mkdir(parents=True, exist_ok=True)
        buf = BytesIO()
        Image.new('RGBA', (4, 4), (255, 0, 0, 0)).save(buf, format='GIF')
        raw = buf.getvalue()
        key = bytes(range(16))
        pad = 16 - len(raw) % 16
        enc = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
        source.write_bytes(enc.update(raw + bytes([pad]) * pad) + enc.finalize() if encrypted else raw)
        out = wx_media.cache_emoticon(tmp_path, digest, key.hex(), str(len(raw)))
        assert out.name == f'emoticon_{digest}.png'
        with Image.open(out) as image:
            assert image.mode == 'RGB' and image.getpixel((0, 0)) == (255, 255, 255)
        source.unlink()
        assert wx_media.cache_emoticon(tmp_path, digest, '', '') == out


def test_window_recovery_obeys_idle_and_cooldown(monkeypatch):
    monkeypatch.setattr(wx_sender, 'find_group_window', Mock(side_effect=wx_sender.WindowMissing('missing')))
    idle = Mock(return_value=(False, 'input_active'))
    reopen = Mock(return_value=False)
    monkeypatch.setattr(wx_desktop, 'pc_is_truly_idle', idle)
    monkeypatch.setattr(wx_sender, 'reopen_chat', reopen)
    sender = wx_sender.Sender(Path('.'), 0)
    assert not sender.ensure_window(sender.root, GROUP, 'target', lambda: True)
    reopen.assert_not_called()
    idle.return_value = (True, 'idle')
    assert not sender.ensure_window(sender.root, GROUP, 'target', lambda: True)
    assert not sender.ensure_window(sender.root, GROUP, 'target', lambda: True)
    reopen.assert_called_once()


def test_private_routing_and_expiry(tmp_path):
    import time

    async def scenario():
        ids = IdMap(':memory:', CONFIG)
        bridge = Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), Mock())
        bridge.sender.send = AsyncMock(return_value=True)
        request = send_request(bridge, OWNER, "reply")
        assert (await bridge.send_action(request))["retcode"] == 1403
        bridge.inbound[peer_key(bridge, OWNER)] = time.monotonic()
        assert (await bridge.send_action(request))["retcode"] == 0
        assert bridge.sender.send.await_args.args[0] == OWNER
        assert (await bridge.send_action({**request, "action": "send_group_msg"}))["retcode"] == 1400

    asyncio.run(scenario())


def test_private_and_group_quote_emoticon(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    reader = Reader(tmp_path / 'database', CONFIG)
    reader.points.update({("fixture", chat): (0, 0) for chat in (USER, GROUP)})
    db = fixture(sqlite3.connect(':memory:'), sender=USER)
    private_table = 'Msg_' + hashlib.md5(USER.encode()).hexdigest()
    group_table = 'Msg_' + hashlib.md5(GROUP.encode()).hexdigest()
    db.execute(f'CREATE TABLE {private_table} AS SELECT * FROM {group_table}')
    markup = '<emoji md5="' + '0' * 32 + '" meaning="fixture"/>'
    add(db, 1, markup, kind=47, age=11)
    db.execute(f'INSERT INTO {private_table} SELECT * FROM {group_table}')
    quote = ('<appmsg><type>57</type><title>看看</title><refermsg><type>47</type>'
             '<svrid>1</svrid><content><![CDATA[' + markup + ']]></content></refermsg></appmsg>')
    add(db, 2, quote, kind=(57 << 32) | 49)
    out = tmp_path / ('emoticon_' + '0' * 32 + '.png')
    out.write_bytes(b'fixture')
    # The standalone group sticker arrives before its media, but the reply cache can resolve it.
    fake = Mock(side_effect=[None, out, out])
    monkeypatch.setattr(reader, 'cached_emoticon', fake)
    rows, _, _ = reader.messages(db, 'fixture')
    private = next(row for row in rows if row[1] == USER)
    group = [row for row in rows if row[1] == GROUP]
    assert private[4] == '' and private[8] == out
    assert group[0][4] == '[动画表情：fixture]' and group[0].image is None
    assert group[1][10] == out
    bridge = Bridge(CONFIG, IdMap(':memory:', CONFIG), reader, Mock())
    first = bridge.message(1, GROUP, USER, 0, group[0][4])
    bridge.remember(first, GROUP, group[0][6])
    reply = bridge.message(2, GROUP, USER, 1, group[1][4], reply_svrid='1',
                           quote_meta=group[1][9], ref_image=out)
    assert reply['message'][0]['type'] == 'reply'
    assert bridge.query_events('get_msg', {'message_id': 1})['message'][0]['data']['file'] == (
        'data:image/png;base64,Zml4dHVyZQ=='
    )


def test_restore_requires_same_pid_title_and_native_identity(tmp_path, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(wx_sender.auto, 'UIAutomationInitializerInThread', nullcontext)
    monkeypatch.setattr(wx_sender, 'account_pids', Mock(return_value=({9}, {9: 0})))
    monkeypatch.setattr(wx_sender, '_matching_restorable_windows', Mock(return_value=[(22, 9)]))
    monkeypatch.setattr(wx_sender, 'window_matches', Mock(return_value=True))
    monkeypatch.setattr(wx_desktop, '_keyboard_idle', Mock(return_value=True))
    scan = Mock(return_value=(22, Mock(Name='wrong', ProcessId=9), True))
    monkeypatch.setattr(wx_sender, '_scan_group_window', scan)
    win = Mock()
    win.GetForegroundWindow.return_value = 50
    win.IsWindowVisible.return_value = False
    monkeypatch.setattr(wx_sender, 'user32', win)
    monkeypatch.setattr(wx_sender.time, 'sleep', Mock())
    monkeypatch.setattr(wx_desktop, 'pc_is_truly_idle', Mock(return_value=(True, 'idle')))
    assert not wx_sender.reopen_chat(tmp_path, GROUP, 'target', 120, lambda: True)
    assert [call.args for call in win.ShowWindow.call_args_list] == [(22, 4), (22, 0)]
    scan.return_value = (22, Mock(Name='target', ProcessId=9), True)
    assert wx_sender.reopen_chat(tmp_path, GROUP, 'target', 120, lambda: True)
    assert scan.call_args.args == ({9}, {9: 0}, GROUP, 'target')


def test_revoked_while_waiting_for_sender_lock(tmp_path):
    from time import monotonic

    async def scenario():
        worker = Mock(return_value=True)
        sender = wx_sender.Sender(tmp_path, 0, worker=worker)
        ids = IdMap(':memory:', CONFIG)
        bridge = Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), sender)
        assert bridge.handle_local(USER, USER, 'hello')
        assert bridge.handle_local(OWNER, OWNER, '/wx批准 1')
        bridge.c = CONFIG | {'coalesce_window_sec': 0}
        now = monotonic()
        queue = asyncio.Queue()
        bridge.inbound[peer_key(bridge, USER)] = now
        queue.put_nowait(bridge.queue_send(send_request(bridge, USER, "private", echo="echo")))
        replied = asyncio.Event()
        ws = Mock(send_json=AsyncMock(side_effect=lambda _: replied.set()))
        async with sender.lock:
            task = asyncio.create_task(bridge.deliver(ws, queue))
            await asyncio.sleep(0)
            assert bridge.handle_local(OWNER, OWNER, '/wx忽略 1')
            assert bridge.handle_local(OWNER, OWNER, '/wx批准 1')
        try:
            await asyncio.wait_for(replied.wait(), 1)
            assert ws.send_json.await_args.args[0]['retcode'] != 0
            worker.assert_not_called()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_restored_window_cannot_use_title_only_replacement(tmp_path, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(wx_sender.auto, 'UIAutomationInitializerInThread', nullcontext)
    monkeypatch.setattr(wx_sender, 'find_group_window', Mock(return_value=(27, Mock(Name='target'), False)))
    controls = Mock()
    monkeypatch.setattr(wx_sender, 'controls', controls)
    assert not wx_sender.send_uia(tmp_path, GROUP, 'target', 'do not send', lambda: True, restored=(22, 9))
    controls.assert_not_called()


def test_uia_error_during_recovery_is_contained(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_desktop, 'pc_is_truly_idle', Mock(return_value=(True, 'idle')))
    opener = Mock(side_effect=wx_sender.COMError(-1, 'window disappeared', None))
    monkeypatch.setattr(wx_sender, 'reopen_chat', opener)
    sender = wx_sender.Sender(tmp_path, 0)
    assert not sender.ensure_window(tmp_path, GROUP, 'target', lambda: True)
    assert not sender.ensure_window(tmp_path, GROUP, 'target', lambda: True)
    opener.assert_called_once()



def test_failed_notice_retries_on_next_request(tmp_path):
    ids = IdMap(':memory:', CONFIG)
    sender = Mock(send=AsyncMock(return_value=False))
    bridge = Bridge(CONFIG, ids, Reader(tmp_path, CONFIG), sender)
    assert bridge.handle_local(USER, USER, 'first')
    asyncio.run(bridge.send_system(*bridge.system_queue.get_nowait()))
    assert bridge.handle_local(USER, USER, 'next')
    sender.send.return_value = True
    asyncio.run(bridge.send_system(*bridge.system_queue.get_nowait()))
    assert bridge.handle_local(USER, USER, 'again')
    assert bridge.system_queue.empty()
    assert sender.send.await_count == 2
    assert bridge.handle_local(USER, USER, '/wx批准 1')
    assert bridge.private_status(USER) == 'pending'


def test_partial_clipboard_write_restores_snapshot_under_lock(tmp_path, monkeypatch):
    import ctypes
    import pytest

    desktop, kernel = Mock(), Mock()
    buffer = ctypes.create_string_buffer(16)
    desktop.EmptyClipboard.return_value = True
    desktop.SetClipboardData.side_effect = [False, True, True]
    kernel.GlobalAlloc.side_effect = [1, 2, 3]
    kernel.GlobalLock.return_value = ctypes.addressof(buffer)
    monkeypatch.setattr(wx_desktop, 'user32', desktop)
    monkeypatch.setattr(wx_desktop, 'kernel', kernel)
    with pytest.raises(OSError):
        wx_desktop._write_clipboard_items([(15, b'files')], restore_on_error=[(13, b'old'), (17, b'dib')])
    assert [c.args[0] for c in desktop.SetClipboardData.call_args_list] == [15, 13, 17]
    assert desktop.EmptyClipboard.call_count == 2



def test_clipboard_unnamed_format_refuses_overwrite(monkeypatch):
    desktop = Mock()
    desktop.EnumClipboardFormats.side_effect = [13, 0xC001, 0]
    desktop.GetClipboardFormatNameW.return_value = 0
    monkeypatch.setattr(wx_desktop, 'user32', desktop)
    monkeypatch.setattr(wx_desktop, '_read_hglobal', lambda *args, **kw: b'old')
    assert wx_desktop._snapshot_clipboard() is None


def test_focus_fallback_stops_after_user_switch(monkeypatch):
    desktop = Mock()
    desktop.GetForegroundWindow.side_effect = [7, 33]
    desktop.SetForegroundWindow.return_value = False
    monkeypatch.setattr(wx_desktop, 'user32', desktop)
    keys = Mock()
    monkeypatch.setattr(wx_desktop, '_send_keys', keys)
    assert not wx_desktop._activate_window(9, 7, lambda: True)
    keys.assert_not_called()
    desktop.BringWindowToTop.assert_not_called()




def test_destroyed_window_stops_before_desktop_access(monkeypatch, tmp_path):
    from contextlib import nullcontext
    monkeypatch.setattr(wx_sender.auto, 'UIAutomationInitializerInThread', nullcontext)
    monkeypatch.setattr(wx_sender, 'account_pids', lambda _: ({9}, {9: 0}))
    monkeypatch.setattr(wx_sender, '_matching_restorable_windows', lambda *_: [])
    desktop = Mock()
    monkeypatch.setattr(wx_sender, 'user32', desktop)
    assert not wx_sender.reopen_chat(tmp_path, GROUP, 'target', 120, lambda: True)
    assert not desktop.mock_calls
