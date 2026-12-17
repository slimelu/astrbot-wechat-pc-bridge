from contextlib import closing
import hashlib
import os
import sqlite3
import time

import pytest

import wx_reader
from wx_reader import Reader


SHARD = "message/message_0.db"
FIRST = "example-existing"
NEW = "example-new"
CONFIG = {"bot_wxid": "example-bot", "owner_wxids": {}, "allowed_groups": [], "trigger_prefix": "/wx "}


def database(path):
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE Name2Id (user_name TEXT)")


def add(path, peer, *messages, listed=True):
    table = "Msg_" + hashlib.md5(peer.encode()).hexdigest()
    with closing(sqlite3.connect(path)) as db, db:
        sender = db.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (peer,)).fetchone()
        if listed and not sender:
            sender = (db.execute("INSERT INTO Name2Id VALUES (?)", (peer,)).lastrowid,)
        db.execute(f"""CREATE TABLE IF NOT EXISTS {table}
                   (local_id INTEGER PRIMARY KEY, sort_seq, server_id, local_type, create_time,
                    real_sender_id, message_content, compress_content, source)""")
        for text in messages:
            db.execute(f"INSERT INTO {table} VALUES(NULL, 1, 3, 1, ?, ?, ?, '', '')",
                       (int(time.time()), sender[0] if sender else 1, text))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_reader, "snapshot",
                        lambda root, name, *_: closing(sqlite3.connect((root / name).as_uri() + "?mode=ro", uri=True)))
    database(tmp_path / SHARD)
    return tmp_path, tmp_path / SHARD


def reader(root):
    return Reader(root, CONFIG, cursor_path=root / "cursor.json")


def poll(instance, *, commit=True):
    rows, acknowledge = instance.poll()
    if commit:
        acknowledge()
    return [row.text for row in rows]


@pytest.mark.parametrize("batch", [("first",), ("first", "second", "third")])
def test_new_table_after_cold_baseline(setup, batch):
    root, path = setup
    add(path, FIRST, "historical")
    r = reader(root)
    assert poll(r) == []
    add(path, NEW, *batch)
    assert poll(r, commit=False) == list(batch)
    assert poll(r) == list(batch)
    assert poll(r) == []
    add(path, NEW, "offline")
    restarted = reader(root)
    assert poll(restarted) == ["offline"]
    assert poll(restarted) == []


def test_delayed_peer_and_first_scan_of_another_shard(setup):
    root, path = setup
    add(path, FIRST, "historical", listed=False)
    r = reader(root)
    assert poll(r) == []
    add(path, FIRST, "arrived while resolving")
    other = path.with_name("message_1.db")
    database(other)
    add(other, NEW, "new shard")
    assert poll(r) == ["arrived while resolving", "new shard"]
    add(other, NEW, "after baseline")
    assert poll(r) == ["after baseline"]


def test_reconnect_and_replacement_at_same_path(setup):
    root, path = setup
    r = reader(root)
    assert poll(r) == []
    away = path.with_suffix(".away")
    path.rename(away)
    assert poll(r) == []
    add(away, NEW, "while disconnected")
    away.rename(path)
    assert poll(r) == ["while disconnected"]
    replacement = path.with_suffix(".next")
    database(replacement)
    add(replacement, FIRST, "restored history")
    add(replacement, NEW, "already delivered", "after saved cursor")
    os.replace(replacement, path)
    assert poll(r) == ["after saved cursor"]
    add(path, "example-later", "after replacement")
    assert poll(r) == ["after replacement"]


def test_failed_scan_does_not_establish_baseline(setup):
    root, path = setup
    with closing(sqlite3.connect(path)) as db:
        db.execute("ALTER TABLE Name2Id RENAME TO Broken")
    r = reader(root)
    assert poll(r) == []
    with closing(sqlite3.connect(path)) as db:
        db.execute("ALTER TABLE Broken RENAME TO Name2Id")
    add(path, FIRST, "historical")
    assert poll(r) == []
    add(path, NEW, "live")
    assert poll(r) == ["live"]


@pytest.mark.parametrize("restart_before_scan", [False, True])
def test_replacement_with_absent_old_table_can_recreate_it(setup, restart_before_scan):
    root, path = setup
    add(path, FIRST, "one", "two", "three")
    instance = reader(root)
    assert poll(instance) == []
    replacement = path.with_suffix(".new")
    database(replacement)
    os.replace(replacement, path)
    if restart_before_scan:
        instance = reader(root)
    assert poll(instance, commit=False) == []
    add(path, FIRST, "first on replacement")
    assert poll(instance) == ["first on replacement"]
    add(path, FIRST, "next")
    assert poll(reader(root)) == ["next"]


def test_group_history_reuses_each_snapshot_for_transcript_context(setup, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from wx_crypto import reader_snapshot
    from wx_history import group_history

    root, first = setup
    second = first.with_name("message_1.db")
    other_shard = "message/message_1.db"
    database(second)
    group = "10000010@chatroom"
    for path in (first, second):
        add(path, group, "seed")
    table = "Msg_" + hashlib.md5(group.encode()).hexdigest()
    messages = {
        first: [(90, 1, 98, "Earlier"), (91, 3, 99, ""),
                (92, 34, 100, '<voicetrans transtext="keyword transcript"/>'),
                (95, 10000, 103, '<sysmsg type="revokemsg"><revokemsg>'
                                 '<content>fixture</content></revokemsg></sysmsg>')],
        second: [(93, 47, 101, ""),
                 (94, 49, 102, "<appmsg><type>57</type><title>Reply</title>"
                  "<refermsg><svrid>90</svrid><content>stale</content></refermsg></appmsg>"),
                 (96, 49, 103, "<appmsg><type>57</type><title>Reply again</title>"
                  "<refermsg><svrid>95</svrid><content>recalled phrase</content></refermsg></appmsg>")],
    }
    for path, records in messages.items():
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"DELETE FROM {table}")
            db.executemany(f"INSERT INTO {table} VALUES(NULL, 1, ?, ?, ?, 1, ?, '', '')", records)

    snapshot_reads = []

    @contextmanager
    def snapshot(snapshot_root, name, *_):
        snapshot_reads.append(name)
        with closing(sqlite3.connect((snapshot_root / name).as_uri() + "?mode=ro", uri=True)) as db:
            yield db

    instance = SimpleNamespace(root=root, config={"allowed_groups": [group]},
                               shards=lambda: [SHARD, other_shard], nicknames={}, cards={})
    instance.refresh_keys = lambda: dict.fromkeys(instance.shards())
    monkeypatch.setattr(reader_snapshot, "snapshot", snapshot)
    output = group_history(instance, group, 1, 6, "keyword", now=104)
    assert "【命中】[语音：keyword transcript]" in output
    assert "[图片]" in output and "[动画表情]" in output
    assert "Reply (回复: Earlier)" in output
    assert "stale" not in output and "recalled phrase" not in output
    assert snapshot_reads == [SHARD, other_shard]
    assert group_history(instance, group, 1, 6, "recalled phrase", now=104) == "所选时间内未找到该关键词。"


def test_forward_shows_titles_only_for_supported_attachment_kinds():
    from xml.etree import ElementTree

    app = ElementTree.fromstring("""<appmsg><recorditem><recordinfo><datalist>
        <dataitem datatype="5"><datatitle>Link title</datatitle></dataitem>
        <dataitem datatype="8"><datatitle>File name</datatitle></dataitem>
        <dataitem datatype="17"><datatitle>Nested chat</datatitle></dataitem>
        <dataitem datatype="5"><datatitle> </datatitle></dataitem>
        <dataitem datatype="4"><datatitle>Ignored</datatitle></dataitem>
        </datalist></recordinfo></recorditem></appmsg>""")
    assert wx_reader.chat_record(app, "Fixture").splitlines() == [
        "[合并转发：Fixture]", "群友：[链接] Link title", "群友：[文件] File name",
        "群友：[聊天记录] Nested chat", "群友：[链接]", "群友：[视频]",
    ]


def test_quote_reuses_share_card_metadata_and_location_details():
    from xml.etree import ElementTree

    share_ref = ElementTree.fromstring("""<refermsg><type>49</type><svrid>81</svrid>
        <content><msg><appmsg><type>5</type><title>Fixture</title>
        <url>https://example.org/item</url><des>Details</des></appmsg>
        <appinfo><appname>Example</appname></appinfo></msg></content></refermsg>""")
    _, _, quote_meta, _, _, ref_share_card = wx_reader.quote(share_ref, "Reply", lambda name: name)
    assert quote_meta[2] == "[分享: Example｜Fixture] https://example.org/item Details"
    assert ref_share_card == {"title": "Example｜Fixture", "desc": "Details", "url": "https://example.org/item"}

    location_ref = ElementTree.fromstring("""<refermsg><type>48</type><svrid>82</svrid>
        <content><![CDATA[<location poiname="Park" label="Main Road"/>]]></content></refermsg>""")
    quote_meta = wx_reader.quote(location_ref, "Reply", lambda name: name)[2]
    assert quote_meta[2] == "[位置分享: Park | 地址: Main Road]"


def test_wxgf_reuses_existing_output_and_invalidates_on_source_change(tmp_path, monkeypatch):
    from datetime import datetime

    import wx_media

    monkeypatch.setattr(wx_media, "DATA", tmp_path)
    now = time.time()
    folder = tmp_path / "msg/attach/fixture" / datetime.fromtimestamp(now).strftime("%Y-%m") / "Img"
    folder.mkdir(parents=True)
    digest = "a" * 32
    source = folder / (digest + ".dat")
    source.write_bytes(b"wxgffirst")
    conversions = []

    def convert(raw):
        conversions.append(raw)
        return b"\x89PNG\r\n\x1a\n" + raw

    monkeypatch.setattr(wx_media, "_wxgf_png", convert)

    def cache():
        return wx_media.cache_image(tmp_path, "fixture", [digest], now, {})

    output = cache()
    assert output.read_bytes().endswith(b"wxgffirst")
    assert cache() == output
    assert conversions == [b"wxgffirst"]
    source.write_bytes(b"wxgfsecond")
    output = cache()
    assert output.read_bytes().endswith(b"wxgfsecond")
    output.unlink()
    assert cache().is_file()
    assert conversions == [b"wxgffirst", b"wxgfsecond", b"wxgfsecond"]


def test_missing_key_never_reads_large_shard(tmp_path, monkeypatch):
    from wx_crypto.reader_snapshot import snapshot

    def unexpected_read(_):
        pytest.fail("read a database without its key")

    monkeypatch.setattr(type(tmp_path), "read_bytes", unexpected_read)
    with pytest.raises(KeyError), snapshot(tmp_path, SHARD, {}, (None, None)):
        pass


def test_wal_shrink_regrow_and_uncommitted_tail(monkeypatch):
    from types import SimpleNamespace
    from wx_crypto import sqlcipher_snapshot as sql

    def page(value):
        return bytes(16) + b"\x10\x00\x02\x02\x50" + bytes([value]) * (sql.PAGE_SIZE - 21)

    frames = [sql.WalFrame(i, size, page(data)) for i, size, data in (
        (3, 0, 31), (2, 2, 21), (2, 2, 22), (3, 3, 32), (2, 0, 23))]
    checked = []

    def decrypt(data, *args):
        checked.append(data[-1])
        return data

    monkeypatch.setattr(sql, "_decrypt_authenticated", decrypt)
    monkeypatch.setattr(sql, "parse_wal", lambda _: SimpleNamespace(report=sql.WalReport(5, 5, 4, 1, 0, 3), frames=frames))
    main = page(1) + page(2) + page(3)
    assert sql.decrypt_snapshot(main, bytes(32), b"wal").data == page(1) + page(22) + page(32)
    assert checked == [1, 2, 3, 31, 21, 22, 32]
    # A truncated page cannot be reused silently on later growth.
    frames[3] = sql.WalFrame(2, 3, page(25))
    with pytest.raises(sql.SnapshotError, match="missing_committed_pages"):
        sql.decrypt_snapshot(main, bytes(32), b"wal")


def test_replacement_with_shorter_table_resumes_from_new_tail(setup):
    root, path = setup
    add(path, FIRST, "one", "two", "three")
    instance = reader(root)
    assert poll(instance) == []
    replacement = path.with_suffix(".new")
    database(replacement)
    add(replacement, FIRST, "restored history")
    os.replace(replacement, path)
    assert poll(instance) == []
    add(path, FIRST, "live")
    assert poll(instance, commit=False) == ["live"]
    assert poll(instance) == ["live"]


def test_contact_title_lookup_does_not_scan_all_contacts_per_character(tmp_path, monkeypatch):
    instance = reader(tmp_path)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE contact(id, username, remark, nick_name);
            CREATE TABLE chatroom_member(room_id, member_id);
            CREATE TABLE chat_room(id, username, owner);
            INSERT INTO contact VALUES (1, 'first', 'Alice', 'Alice'), (2, 'second', 'Bob', 'Alice');
        """)
        instance.contacts(db)
        assert instance.unique_title("first") is None
        assert instance.unique_title("second") == "Bob"
        db.execute("UPDATE contact SET nick_name='Bob' WHERE id=2")
        instance.contacts(db)

    class NoScan(dict):
        def items(self):
            pytest.fail("scanned contact names in a send guard")

    instance.names = NoScan(instance.names)
    assert instance.unique_title("first") == "Alice"
    assert instance.unique_title("second") == "Bob"


def test_reader_skips_schema_probes_for_quiet_tables(setup):
    root, path = setup
    add(path, FIRST, "historical")
    instance = reader(root)
    assert poll(instance) == []
    with closing(sqlite3.connect(path)) as db:
        probes = []
        db.set_trace_callback(probes.append)
        instance.messages(db, SHARD, file_id=wx_reader.fingerprint(path)[2:])
    assert not any("table_info" in query.lower() for query in probes)


def test_failed_id_map_setup_closes_connection(monkeypatch):
    from id_map import IdMap

    connection = sqlite3.connect(":memory:")
    monkeypatch.setattr(sqlite3, "connect", lambda *_: connection)
    with pytest.raises(ValueError):
        IdMap(":memory:", dict(CONFIG, bot_self_id=5, group_ids={"room": 5}))
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
    connection.close()


@pytest.mark.parametrize("now", [110, 3695])  # Original can predate the requested history window.
@pytest.mark.parametrize("reverse", [False, True])
def test_history_hides_withdrawn_cross_shard_data_and_quotes(setup, monkeypatch, reverse, now):
    from wx_crypto import reader_snapshot
    import wx_history
    from .test_wechat_bridge import GROUP

    root, first = setup
    second = first.with_name("message_1.db")
    database(second)
    table = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()
    for path in (first, second):
        add(path, GROUP, "seed")
    with closing(sqlite3.connect(first)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=2, create_time=90, message_content='withdrawn'")
        db.execute(f"INSERT INTO {table} VALUES(NULL, 1, 3, 49, 100, 1, ?, '', '')",
                   ("<appmsg><type>57</type><title>visible</title><refermsg><svrid>2</svrid></refermsg></appmsg>",))
    with closing(sqlite3.connect(second)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=2, create_time=90, local_type=10000, message_content=?",
                   ('<sysmsg type="revokemsg"><revokemsg><content>fixture</content></revokemsg></sysmsg>',))
    instance = Reader(root, dict(CONFIG, allowed_groups=[GROUP]))
    shards = instance.shards()[::-1 if reverse else 1]
    monkeypatch.setattr(instance, "shards", lambda: shards)
    monkeypatch.setattr(reader_snapshot, "snapshot", wx_reader.snapshot)
    instance.refresh_keys = lambda: dict.fromkeys(shards)
    for needle in (None, "visible", "withdrawn"):
        output = wx_history.group_history(instance, GROUP, 1, 10, needle, now=now)
        assert "withdrawn" not in output
        if needle != "withdrawn":
            assert "visible" in output


def test_withdrawn_document_in_another_shard_is_never_returned(setup, monkeypatch):
    from wx_crypto import reader_snapshot, app_metadata
    import wx_history

    root, first = setup
    second = first.with_name("message_1.db")
    database(second)
    table = "Msg_" + hashlib.md5(FIRST.encode()).hexdigest()
    for path in (first, second):
        add(path, FIRST, "document")
    with closing(sqlite3.connect(first)) as db, db:
        db.execute(f"UPDATE {table} SET local_type=49")
    with closing(sqlite3.connect(second)) as db, db:
        db.execute(f"UPDATE {table} SET local_type=10000, message_content=?",
                   ('<sysmsg type="revokemsg"><revokemsg><content>fixture</content></revokemsg></sysmsg>',))
    instance = reader(root)
    monkeypatch.setattr(app_metadata, "document_metadata", lambda *_: {"title": "withdrawn"})
    monkeypatch.setattr(reader_snapshot, "snapshot", wx_reader.snapshot)
    instance.refresh_keys = lambda: dict.fromkeys(instance.shards())
    assert wx_history.quoted_document(instance, FIRST, 3) is None


def test_cursor_write_error_retries_while_database_is_idle(setup, monkeypatch):
    root, path = setup
    add(path, FIRST, "seed")
    instance = reader(root)
    write = wx_reader.atomic_write
    writes = []

    def transient(*args):
        writes.append(args)
        if len(writes) == 1:
            raise PermissionError
        write(*args)

    monkeypatch.setattr(wx_reader, "atomic_write", transient)
    for _ in range(4):
        assert not poll(instance)
    assert len(writes) == 2
    assert reader(root).points == instance.points


def test_key_retry_logs_once_per_failure_episode(tmp_path, monkeypatch):
    from unittest.mock import Mock

    instance = reader(tmp_path)
    monkeypatch.setattr(wx_reader, "fingerprint", lambda path: (1,) if path.name.endswith(".dpapi") else None)
    read = Mock(side_effect=[OSError(), OSError(), {}, OSError()])
    monkeypatch.setattr(wx_reader, "read_keys", read)
    warn = Mock()
    monkeypatch.setattr(wx_reader.logging, "warning", warn)
    for _ in range(3):
        poll(instance)
    assert read.call_count == 3 and warn.call_count == 1
    instance.key_stamp = None
    poll(instance)
    assert warn.call_count == 2


def test_transient_shard_directory_denial_keeps_poll_alive(setup, monkeypatch):
    root, path = setup
    inst = reader(root)
    add(path, FIRST, "seed")
    assert poll(inst) == []
    add(path, FIRST, "new")
    with monkeypatch.context() as mp:
        mp.setattr(inst, "shards", lambda: (_ for _ in ()).throw(PermissionError()))
        assert poll(inst) == []
    assert poll(inst) == ["new"]


@pytest.mark.asyncio
async def test_new_row_after_shorter_database_is_not_bound_to_old_message(setup, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bridge import Bridge
    from id_map import IdMap

    root, path = setup
    config = dict(CONFIG, owner_wxids={FIRST: 200}, bot_self_id=100, poll_interval_sec=0)
    db_reader = Reader(root, config)
    ids = IdMap(":memory:", config)
    bot = Bridge(config, ids, db_reader, None)
    bot.ws = SimpleNamespace(closed=False, send_json=AsyncMock())
    monkeypatch.setattr("bridge.wx_media.cleanup_media", lambda: None)
    monkeypatch.setattr("bridge.observe_foreground", lambda: None)
    import asyncio

    async def one():
        with monkeypatch.context() as mp:
            mp.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await bot.poll()

    with closing(ids.db):
        add(path, FIRST, "original baseline")
        await one()
        add(path, FIRST, "previous")
        await one()
        replacement = path.with_suffix(".new")
        database(replacement)
        add(replacement, FIRST, "restored baseline")
        os.replace(replacement, path)
        await one()
        add(path, FIRST, "current")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"UPDATE {wx_reader.message_table(FIRST)} SET server_id=5 WHERE local_id=2")
        await one()
        assert [call.args[0]["raw_message"] for call in bot.ws.send_json.await_args_list] == ["previous", "current"]


def test_key_stat_error_is_retried(tmp_path, monkeypatch):
    instance = reader(tmp_path)
    stamp = wx_reader.fingerprint

    def denied(path):
        if path.name.endswith(".dpapi"):
            raise PermissionError
        return stamp(path)

    monkeypatch.setattr(wx_reader, "fingerprint", denied)
    assert poll(instance) == []


@pytest.mark.parametrize('restored', [('shorter',), ('one', 'two'), ('one', 'two', 'three')])
def test_replaced_table_drops_old_pending_media(setup, restored):
    from concurrent.futures import Future
    from wx_reader import MessageRow

    root, path = setup
    add(path, FIRST, "old", "deleted")
    instance = reader(root)
    assert poll(instance) == []
    key = f"{FIRST}:{SHARD}:2:1"
    event = MessageRow(key, FIRST, FIRST, 1, "old result")
    job = Future()
    instance.group_media_jobs["image", FIRST, f"{SHARD}:2"] = job
    instance.group_media_pending[key] = (0, event, 3, job, None, None)
    changed = path.with_suffix(".changed")
    database(changed)
    instance.awaiting_ids.add(key.rsplit(':', 1)[0])
    add(changed, FIRST, *restored)
    os.replace(changed, path)
    assert poll(instance) == list(restored[2:])
    assert not instance.awaiting_ids and (SHARD, FIRST) in instance.rebased
    assert job.cancelled() and not instance.group_media_pending and not instance.group_media_jobs


def test_same_file_truncation_resets_only_the_affected_cursor(setup):
    root, path = setup
    inst = reader(root)
    add(path, FIRST, "one", "two", "three")
    add(path, NEW, "unchanged")
    assert poll(inst) == []
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"DELETE FROM {wx_reader.message_table(FIRST)} WHERE local_id>1")
    assert poll(inst) == []
    add(path, FIRST, "new row 2")
    add(path, NEW, "other new row")
    assert set(poll(inst)) == {"new row 2", "other new row"}


@pytest.mark.asyncio
@pytest.mark.parametrize("location,cached", [("prior", False), ("other", False), ("live", False),
                                             ("other", True), ("unavailable", True), ("missing_key", True)])
async def test_quote_after_restart_respects_old_withdrawals(setup, monkeypatch, location, cached):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from bridge import Bridge
    from id_map import IdMap

    root, path = setup
    other = path.with_name("message_1.db")
    database(other)
    table = wx_reader.message_table(FIRST)
    add(path, FIRST, "old body")
    withdrawn = location in ("prior", "other")
    if withdrawn:
        xml = '<sysmsg type="revokemsg"><revokemsg><content>removed</content></revokemsg></sysmsg>'
        target = other if location == "other" else path
        add(target, FIRST, xml)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute(f"UPDATE {table} SET create_time=1,local_type=10000 WHERE message_content=?", (xml,))
        if location == "prior":
            add(path, FIRST, "replayed old body")
    config = dict(CONFIG, bot_self_id=100, owner_wxids={FIRST: 101})
    inst = Reader(root, config)
    inst.keys = {SHARD: {}, "message/message_1.db": {}}
    assert poll(inst) == []
    if location == "missing_key":
        inst.keys.pop("message/message_1.db")
    if location == "unavailable":
        snapshot = wx_reader.snapshot

        def changed(root, name, *args):
            if name != SHARD:
                raise OSError
            return snapshot(root, name, *args)

        monkeypatch.setattr(wx_reader, "snapshot", changed)
    reply = ("<appmsg><type>57</type><title>new question</title><refermsg><type>1</type>"
             "<svrid>3</svrid><fromusr>example-existing</fromusr><createtime>1</createtime>"
             "<content>old body</content></refermsg></appmsg>")
    add(path, FIRST, reply)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=8,local_type=49 WHERE message_content=?", (reply,))
    rows, ack = inst.poll()
    *withdrawals, row = rows
    assert [r.server_id for r in withdrawals if r.text is wx_reader.RECALL] == ([3] if withdrawn else [])
    unverified = location in ("unavailable", "missing_key")
    assert row.reply_server_id == ("" if unverified else "3")
    assert bool(row.quote_meta) == (not withdrawn and not unverified)
    if unverified:
        assert row.text == "new question"
        assert not any((row.ref_image, row.image, row.video, row.attachment))
    if cached:
        ids = IdMap(":memory:", config)
        with closing(ids.db):
            bridge = Bridge(config, ids, inst, Mock())
            bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())
            original = wx_reader.MessageRow(f"{FIRST}:{SHARD}:1:1", FIRST, FIRST, 1, "old body",
                                             server_id=3, video={"paths": []})
            assert await bridge._report_rows(bridge.ws, [original])
            mid = bridge.ws.send_json.await_args.args[0]["message_id"]
            assert await bridge._report_rows(bridge.ws, rows)
            frames = [call.args[0] for call in bridge.ws.send_json.await_args_list]
            assert "new question" in frames[-1]["raw_message"]
            assert ("wx_reply_video" in frames[-1]) == (not withdrawn and not unverified)
            if unverified:
                assert "old body" not in str(frames[-1])
            assert (mid in bridge.cache) is not withdrawn
            assert [f["post_type"] for f in frames] == (["message", "notice", "message"] if withdrawn
                                                       else ["message", "message"])
    ack()


@pytest.mark.parametrize("failure", [OSError, TypeError, sqlite3.OperationalError])
def test_quote_retry_never_returns_unverified_body(setup, monkeypatch, failure):
    from unittest.mock import Mock
    inst = reader(setup[0])
    inst.keys = {"other": {}}
    monkeypatch.setattr(inst, "shards", lambda: [SHARD, "other"])
    check = Mock(side_effect=failure)
    monkeypatch.setattr(inst, "_shard_reference", check)
    with pytest.raises(failure):
        inst.other_shard_reference(SHARD, "table", 1, True, (FIRST, 1))
    assert check.call_count == 2


def test_quoted_body_reuses_only_unchanged_shard_withdrawals(setup, monkeypatch):
    root, path = setup
    other = path.with_name("message_1.db")
    database(other)
    add(other, FIRST, "body")
    inst = reader(root)
    inst.keys = {SHARD: {}, "message/message_1.db": {}}
    table = wx_reader.message_table(FIRST)
    opens = []
    real = wx_reader.snapshot

    def snapshot(*args):
        opens.append(args[1])
        return real(*args)

    monkeypatch.setattr(wx_reader, "snapshot", snapshot)
    original = FIRST, 1
    for _ in range(3):
        assert inst.other_shard_reference(SHARD, table, 3, False, original) == original
    assert opens == ["message/message_1.db"]
    xml = '<sysmsg type="revokemsg"><revokemsg><content>removed</content></revokemsg></sysmsg>'
    with closing(sqlite3.connect(other)) as db, db:
        db.execute(f"UPDATE {table} SET local_type=10000,message_content=?", (xml,))
    assert inst.other_shard_reference(SHARD, table, 3, False, original) is wx_reader.RECALL
    assert len(opens) == 2


def test_keyword_history_releases_obsolete_shards_before_next_open(setup, monkeypatch):
    from contextlib import contextmanager
    from wx_crypto import reader_snapshot
    from wx_history import group_history
    from .test_wechat_bridge import GROUP

    root, old = setup
    current = old.with_name("message_1.db")
    database(current)
    add(old, GROUP, "old text")
    add(current, GROUP, "current text")
    with closing(sqlite3.connect(old)) as db, db:
        db.execute(f"UPDATE {wx_reader.message_table(GROUP)} SET create_time=1")
    opened = []

    @contextmanager
    def snapshot(root, name, *_):
        assert not opened
        opened.append(name)
        try:
            with closing(sqlite3.connect((root / name).as_uri() + "?mode=ro", uri=True)) as db:
                yield db
        finally:
            opened.pop()

    inst = Reader(root, dict(CONFIG, allowed_groups=[GROUP]))
    monkeypatch.setattr(reader_snapshot, "snapshot", snapshot)
    inst.refresh_keys = lambda: dict.fromkeys(inst.shards())
    assert "current text" in group_history(inst, GROUP, 1, 6, "current")
    assert not opened


def test_all_history_fails_when_shard_key_is_missing(setup, monkeypatch):
    import wx_history
    from wx_crypto import reader_snapshot
    from .test_wechat_bridge import GROUP

    root, path = setup
    database(path.with_name("message_1.db"))
    add(path, GROUP, "old text")
    inst = Reader(root, dict(CONFIG, allowed_groups=[GROUP]))
    inst.refresh_keys = lambda: {SHARD: "fixture"}
    monkeypatch.setattr(reader_snapshot, "snapshot", wx_reader.snapshot)
    for query, args in ((wx_history.group_history, (1, 10)), (wx_history.group_history, (1, 10, "old")),
                        (wx_history.quoted_document, (3,)), (wx_history.late_voice, (3,))):
        with pytest.raises(KeyError, match="missing shard key"):
            query(inst, GROUP, *args)


@pytest.mark.asyncio
async def test_pending_media_binds_late_server_id_before_cross_shard_recall(setup):
    from concurrent.futures import Future
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from bridge import Bridge
    from id_map import IdMap
    from .test_wechat_bridge import CONFIG as config, GROUP, USER

    root, path = setup
    other = path.with_name("message_1.db")
    database(other)
    for shard in (path, other):
        add(shard, GROUP, "prior")
    table = wx_reader.message_table(GROUP)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=0")
    inst = Reader(root, config)
    assert poll(inst) == []
    image = Future()
    key = f"{GROUP}:{SHARD}:1:1"
    event = wx_reader.MessageRow(key, GROUP, USER, 1, "[image]")
    inst.group_media_pending[key] = time.monotonic() + 60, event, 3, image, None, None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=127")
    with closing(sqlite3.connect(other)) as db, db:
        db.execute(f"UPDATE {table} SET server_id=127,local_type=10000,sort_seq=?,message_content=?",
                   (int(time.time() * 1000), '<sysmsg type="revokemsg"><revokemsg><content>x</content></revokemsg></sysmsg>'))
    ids = IdMap(":memory:", config)
    with closing(ids.db):
        bridge = Bridge(config, ids, inst, Mock())
        bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())
        for _ in range(2):
            rows, commit = inst.poll()
            assert await bridge._report_rows(bridge.ws, rows)
            commit()
            if not image.done():
                image.set_result(root / "old.png")
        bridge.ws.send_json.assert_not_awaited()
        assert not inst.group_media_pending


def test_restart_reads_each_conversation_tail_once(setup, monkeypatch):
    from unittest.mock import Mock

    root, path = setup
    add(path, FIRST, "baseline")
    assert poll(reader(root)) == []
    add(path, FIRST, "while offline")
    restarted = reader(root)
    tail = Mock(wraps=restarted._tail)
    monkeypatch.setattr(restarted, "_tail", tail)
    assert poll(restarted) == ["while offline"]
    tail.assert_called_once()
    assert poll(restarted) == []
    tail.assert_called_once()
