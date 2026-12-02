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
