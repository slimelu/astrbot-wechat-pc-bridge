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
    add(other, NEW, "also historical")
    assert poll(r) == ["arrived while resolving"]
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
    monkeypatch.setattr(reader_snapshot, "read_keys", lambda: dict.fromkeys(instance.shards()))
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
