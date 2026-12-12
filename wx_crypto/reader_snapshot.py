"""Open a fingerprint-checked, in-memory read-only database snapshot."""

from contextlib import closing, contextmanager
from functools import lru_cache
import hashlib
import sqlite3

from runtime import protected
from wx_crypto.sqlcipher_snapshot import decrypt_snapshot

CONTACT = "contact/contact.db"


@lru_cache(maxsize=8192)
def message_table(peer):
    return "Msg_" + hashlib.md5(peer.encode(), usedforsecurity=False).hexdigest()


def fingerprint(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino
    except FileNotFoundError:
        return None


@contextmanager
def snapshot(root, name, keys, stamp):
    key = bytes.fromhex(keys[name])
    main, wal = root / name, root / (name + "-wal")
    raw = main.read_bytes()
    tail = wal.read_bytes() if stamp[1] else b""
    if stamp != (fingerprint(main), fingerprint(wal)):
        raise ValueError("snapshot_changed")
    plain = decrypt_snapshot(raw, key, tail or None).data
    del raw, tail
    with closing(sqlite3.connect(":memory:")) as db:
        if plain[18:20] != b"\x01\x01":
            plain = b"".join((plain[:18], b"\x01\x01", memoryview(plain)[20:]))
        db.deserialize(plain)
        del plain
        db.executescript("PRAGMA temp_store=MEMORY; PRAGMA query_only=ON;")
        yield db


def read_keys():
    return {k.replace(chr(92), "/"): v for k, v in protected("account-keys.dpapi").items()}


