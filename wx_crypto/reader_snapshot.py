"""Open a fingerprint-checked, in-memory read-only database snapshot."""

from contextlib import closing, contextmanager
import sqlite3

from runtime import protected
from wx_crypto.sqlcipher_snapshot import decrypt_snapshot

CONTACT = "contact/contact.db"


def fingerprint(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino
    except FileNotFoundError:
        return None


@contextmanager
def snapshot(root, name, keys, stamp):
    main, wal = root / name, root / (name + "-wal")
    raw = main.read_bytes()
    tail = wal.read_bytes() if stamp[1] else b""
    if stamp != (fingerprint(main), fingerprint(wal)):
        raise ValueError("snapshot_changed")
    plain = decrypt_snapshot(raw, bytes.fromhex(keys[name]), tail or None).data
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(plain[:18] + b"\x01\x01" + plain[20:])
        del raw, tail, plain
        db.executescript("PRAGMA temp_store=MEMORY; PRAGMA query_only=ON;")
        yield db


def read_keys():
    return {k.replace(chr(92), "/"): v for k, v in protected("account-keys.dpapi").items()}


