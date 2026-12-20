"""Synthetic SQLCipher fixtures. Only authenticated ciphertext goes to disk."""
import hmac
import sqlite3
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wx_crypto import reader_snapshot as cache, sqlcipher_snapshot as sql

KEY = bytes(range(32))
SALT = bytes(range(16))
NAME = "message/message_0.db"


def encrypted(number, version=1, pages=1):
    start = 16 if number == 1 else 0
    body = bytearray(4016)
    if start:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(f"PRAGMA user_version={version}")
            body[:] = db.serialize()[:4016]
        body[20] = 80
        struct.pack_into(">I", body, 28, pages)
        struct.pack_into(">H", body, 105, 4016)
    iv = struct.pack(">QQ", version, number)
    cipher = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()
    payload = cipher.update(body[start:]) + cipher.finalize() + iv
    mac = sql._key_material(KEY, SALT)[2]
    return SALT[:start] + payload + hmac.digest(mac, payload + struct.pack("<I", number), "sha512")


def wal(*versions, pages=1):
    head = struct.pack(">6I", 0x377F0682, 3007000, 4096, 0, 1, 2)
    state = sql._checksum(head, (0, 0), "<")
    raw = head + struct.pack(">II", *state)
    for version in versions:
        prefix = struct.pack(">II", 1, pages if version > 0 else 0)
        data = encrypted(1, abs(version), pages)
        state = sql._checksum(prefix + data, state, "<")
        raw += prefix + head[16:] + struct.pack(">II", *state) + data
    return raw


def version(root, key=KEY):
    stamp = tuple(cache.fingerprint(root / (NAME + ext)) for ext in ("", "-wal"))
    with cache.snapshot(root, NAME, {NAME: key.hex()}, stamp) as db:
        assert db.execute("PRAGMA temp_store").fetchone() == (2,)
        assert db.execute("PRAGMA query_only").fetchone() == (1,)
        assert db.execute("PRAGMA database_list").fetchone()[2] == ""
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_cache_commit_reset_key_and_replacement(tmp_path, monkeypatch):
    main = tmp_path / NAME
    main.parent.mkdir()
    main.write_bytes(encrypted(1))
    tail = Path(str(main) + "-wal")
    initial = cache.cache_stats()
    with patch.object(sql, "_decrypt_authenticated", wraps=sql._decrypt_authenticated) as decrypt:
        with ThreadPoolExecutor(4) as pool:
            assert list(pool.map(version, [tmp_path] * 8)) == [1] * 8
        assert decrypt.call_count == 1
        counts = cache.cache_stats()
        assert counts["hits"] == initial["hits"] + 7 and counts["misses"] == initial["misses"] + 1
        assert counts["bytes"] >= 4096
        tail.write_bytes(wal(2, -3))
        assert version(tmp_path) == 2 and decrypt.call_count == 2
        tail.write_bytes(wal(2, 3))
        assert version(tmp_path) == 3 and decrypt.call_count == 3
        tail.write_bytes(wal(4))
        assert version(tmp_path) == 4 and decrypt.call_count == 4
        bad = bytearray(wal(4, 5))
        bad[-1] ^= 1
        tail.write_bytes(bad)
        with pytest.raises(sql.SnapshotError):
            version(tmp_path)
        tail.write_bytes(b"")
        assert version(tmp_path) == 1
        with pytest.raises(sql.SnapshotError):
            version(tmp_path, bytes(32))
        new = main.with_suffix(".next")
        new.write_bytes(encrypted(1, 6))
        new.replace(main)
        assert version(tmp_path) == 6
        assert set(main.parent.iterdir()) == {main, tail}
        monkeypatch.setattr(cache, "_MAX_BYTES", 1024)
        assert version(tmp_path) == 6 and not cache._cache
        assert cache.cache_stats()["evictions"] > initial["evictions"] and cache.cache_stats()["bytes"] == 0


def test_key_revocation_drops_cache(tmp_path, monkeypatch):
    import wx_reader
    main = tmp_path / NAME
    main.parent.mkdir()
    main.write_bytes(encrypted(1))
    assert version(tmp_path) == 1
    reader = wx_reader.Reader(tmp_path, {})
    reader.keys, reader.key_stamp = {NAME: KEY.hex()}, (1,)
    monkeypatch.setattr(wx_reader, "fingerprint", lambda _: None)
    monkeypatch.setattr(wx_reader, "read_keys", lambda: (_ for _ in ()).throw(OSError()))
    assert reader.refresh_keys() == {}
    monkeypatch.setattr(wx_reader, "fingerprint", lambda _: (2,))
    with pytest.raises(OSError):
        reader.refresh_keys()
    assert not reader.keys and not any(item[0] == main for item in cache._cache)


def test_ffmpeg_mp3_and_wav():
    import wx_media
    import wx_voice
    for fmt in ("mp3", "wav"):
        raw = subprocess.check_output(
            [wx_media.ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
             "sine=frequency=330:duration=1.5", "-f", fmt, "pipe:1"],
            timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        pcm, duration = wx_voice.load_voice_pcm(raw, rate=48000, channels=2)
        assert any(pcm) and 1.4 <= duration < 1.7
    assert "audioop" not in Path(wx_voice.__file__).read_text(encoding="utf8")


def test_gate_labels():
    import dashboard
    import wx_desktop
    assert dashboard.GATE_REASONS is wx_desktop.GATE_REASONS
    page = Path(dashboard.__file__).with_suffix(".html").read_text(encoding="utf8")
    for reason in dashboard.GATE_REASONS:
        assert reason.endswith("_check_error") or reason + ":" in page


def test_setup_can_probe_keys_before_account_binding(monkeypatch, tmp_path):
    import wx_reader
    reader = wx_reader.Reader(tmp_path, {})
    monkeypatch.setattr(wx_reader, "fingerprint", lambda _: (1,))
    with patch.object(wx_reader, "read_keys", return_value={NAME: "synthetic"}) as load:
        assert reader.refresh_keys() is reader.keys
        assert reader.refresh_keys()[NAME] == "synthetic"
        load.assert_called_once()
