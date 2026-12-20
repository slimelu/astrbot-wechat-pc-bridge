"""Open a fingerprint-checked, in-memory read-only database snapshot."""

from contextlib import closing, contextmanager
from collections import OrderedDict
from threading import Lock
from functools import lru_cache
import hashlib
import sqlite3

from runtime import protected
from wx_crypto.sqlcipher_snapshot import FRAME_SIZE, PAGE_SIZE, apply_wal, decrypt_snapshot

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


_cache = OrderedDict()
_cache_lock = Lock()
_MAX_BYTES = 96 * 1024 * 1024
_MAX_ENTRIES = 8
_stats = dict(hits=0, misses=0, bytes=0, evictions=0)


def cache_stats():
    # The writer may be decrypting a large file. Never block the event loop here.
    return _stats.copy()


def _size():
    return sum(len(b) + len(p) + (0 if b is m else len(m)) for b, _, m, p in _cache.values())


def clear_snapshots(root):
    with _cache_lock:
        for identity in list(_cache):
            if identity[0].is_relative_to(root.absolute()):
                del _cache[identity]
        _stats['bytes'] = _size()


def _snapshot_bytes(main, wal, key, stamp):
    identity = main.absolute(), stamp[0], hashlib.sha256(key).digest()
    with _cache_lock:
        entry = _cache.get(identity)
        _stats['misses' if entry is None else 'hits'] += 1
        if entry is None:
            raw = main.read_bytes()
            base = decrypt_snapshot(raw, key).data
            salt = raw[:16] if len(key) == 32 else key[32:]
            previous, prefix = base, b""
        else:
            base, salt, previous, prefix = entry
        tail = wal.read_bytes() if stamp[1] else b""
        if stamp != (fingerprint(main), fingerprint(wal)):
            raise ValueError("snapshot_changed")
        merged = base
        if tail:
            resume = prefix and tail.startswith(prefix)
            count = (len(prefix) - 32) // FRAME_SIZE if resume else 0
            result = apply_wal(previous if resume else base, key, salt, tail,
                               len(base) // PAGE_SIZE, count)
            merged = result.data
            end = result.wal.committed_frames
            prefix = tail[:32 + end * FRAME_SIZE] if end else b""
        else:
            prefix = b""
        for old in list(_cache):
            if old[0] == identity[0]:
                del _cache[old]
        _cache[identity] = base, salt, merged, prefix
        while len(_cache) > _MAX_ENTRIES or _size() > _MAX_BYTES:
            _cache.popitem(last=False)
            _stats['evictions'] += 1
        _stats['bytes'] = _size()
        return merged


@contextmanager
def snapshot(root, name, keys, stamp):
    key = bytes.fromhex(keys[name])
    plain = _snapshot_bytes(root / name, root / (name + "-wal"), key, stamp)
    with closing(sqlite3.connect(":memory:")) as db:
        if plain[18:20] != b"\x01\x01":
            plain = b"".join((plain[:18], b"\x01\x01", memoryview(plain)[20:]))
        db.deserialize(plain)
        del plain
        db.executescript("PRAGMA temp_store=MEMORY; PRAGMA query_only=ON;")
        yield db


def read_keys():
    return {k.replace(chr(92), "/"): v for k, v in protected("account-keys.dpapi").items()}


