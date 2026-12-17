"""In-memory, fail-closed SQLCipher4 snapshot diagnostics (4096-byte pages).

No file, process, registry, network, logging or vendor imports. Callers supply
already frozen bytes and an existing raw key. This module does not acquire keys
or establish filesystem snapshot consistency. Plaintext is returned only in
Snapshot.data, excluded from repr; never serialize that field into reports.

WAL format/checksum: https://www.sqlite.org/fileformat.html#wal_format
Only the current-generation prefix is examined. A salt mismatch terminates that
prefix; remaining frames are counted, never resumed or authenticated. Only frames through
the last valid commit are decrypted. Partial, uncommitted tails are ignored.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE_SIZE = 4096
RESERVE_SIZE = 80
FRAME_SIZE = 24 + PAGE_SIZE
MAX_PAGE = 0xFFFFFFFE
SQLITE_HEADER = b"SQLite format 3\x00"


class SnapshotError(ValueError):
    """Fixed diagnostic reason only; never includes data, salts, or keys."""


@dataclass(frozen=True)
class WalReport:
    total_frames: int
    validated_frames: int
    committed_frames: int
    uncommitted_frames: int
    old_generation_tail_frames: int
    database_pages: int


@dataclass(frozen=True)
class WalFrame:
    page_number: int
    database_pages: int
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class WalScan:
    report: WalReport
    frames: tuple[WalFrame, ...] = field(repr=False)


@dataclass(frozen=True)
class Snapshot:
    data: bytes = field(repr=False)
    main_pages: int
    wal: WalReport | None


def _page_number(number):
    if type(number) is not int or not 1 <= number <= MAX_PAGE:
        raise SnapshotError("invalid_page_number")


def _key_material(key, salt):
    if not isinstance(key, bytes) or len(key) not in (32, 48):
        raise SnapshotError("invalid_key_length")
    if len(key) == 48:
        if salt is not None and salt != key[32:]:
            raise SnapshotError("explicit_salt_mismatch")
        salt = key[32:]
    if not isinstance(salt, bytes) or len(salt) != 16:
        raise SnapshotError("database_salt_required")
    mac_salt = bytes(value ^ 0x3A for value in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", key[:32], mac_salt, 2, dklen=32)
    return key[:32], salt, mac_key


def _decrypt_authenticated(page, key, salt, mac_key, number, explicit):
    if not isinstance(page, bytes) or len(page) != PAGE_SIZE:
        raise SnapshotError("invalid_page_length")
    _page_number(number)
    start = 16 if number == 1 else 0
    encrypted = page[start:4016]
    iv = page[4016:4032]
    expected = hmac.new(mac_key, encrypted + iv + struct.pack("<I", number), "sha512").digest()
    if not hmac.compare_digest(expected, page[4032:]):
        raise SnapshotError("page_hmac_mismatch")
    if number == 1:
        if explicit and page[:16] != SQLITE_HEADER:
            raise SnapshotError("invalid_plaintext_header")
        if not explicit and page[:16] != salt:
            raise SnapshotError("page_one_salt_mismatch")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(encrypted) + decryptor.finalize()
    return (SQLITE_HEADER if number == 1 else b"") + plain + b"\x00" * RESERVE_SIZE


def decrypt_page(page: bytes, key: bytes, page_number: int, *, salt: bytes | None = None) -> bytes:
    """Authenticate then decrypt one page; 32-byte keys need DB salt after page 1.

    A 48-byte key means 32-byte raw AES key + explicit 16-byte salt, with a
    plaintext SQLite header on page 1. Unsupported layouts fail, never guess.
    """
    if not isinstance(page, bytes) or len(page) != PAGE_SIZE:
        raise SnapshotError("invalid_page_length")
    _page_number(page_number)
    if isinstance(key, bytes) and len(key) == 32 and salt is None and page_number == 1:
        salt = page[:16]
    enc_key, salt, mac_key = _key_material(key, salt)
    return _decrypt_authenticated(page, enc_key, salt, mac_key, page_number, len(key) == 48)


def _checksum(data, state, endian):
    first, second = state
    for left, right in struct.iter_unpack(endian + "II", data):
        first = (first + left + second) & 0xFFFFFFFF
        second = (second + right + first) & 0xFFFFFFFF
    return first, second


def parse_wal(wal: bytes) -> WalScan:
    return _scan_wal(wal, 0)


def _scan_wal(wal, _verified):
    """Verify framing, header and cumulative checksums; no page decryption.

    The report's committed_frames is the last commit frame index, not a count
    of transactions. database_pages is zero if the WAL has no valid commit.
    Salt-mismatched tail frames are intentionally not claimed as validated.
    """
    if not isinstance(wal, bytes) or len(wal) < 32:
        raise SnapshotError("truncated_wal")
    magic, version, page_size = struct.unpack(">III", wal[:12])
    if magic not in (0x377F0682, 0x377F0683):
        raise SnapshotError("unsupported_wal_magic")
    if version != 3007000:
        raise SnapshotError("unsupported_wal_version")
    if page_size != PAGE_SIZE:
        raise SnapshotError("unsupported_wal_page_size")
    endian = "<" if magic == 0x377F0682 else ">"
    state = _checksum(wal[:24], (0, 0), endian)
    if state != struct.unpack(">II", wal[24:32]):
        raise SnapshotError("wal_header_checksum_mismatch")
    salt = wal[16:24]
    total = (len(wal) - 32) // FRAME_SIZE
    frames = []
    last_commit = database_pages = 0
    # Only resume at a byte-identical, previously verified commit boundary.
    if _verified:
        offset = 32 + (_verified - 1) * FRAME_SIZE
        state = struct.unpack_from(">II", wal, offset + 16)
        database_pages = struct.unpack_from(">I", wal, offset + 4)[0]
        last_commit = _verified
    for index in range(_verified, total):
        offset = 32 + index * FRAME_SIZE
        header = wal[offset:offset + 24]
        if header[8:16] != salt:
            break
        number, size = struct.unpack(">II", header[:8])
        if size > MAX_PAGE:
            raise SnapshotError("invalid_commit_size")
        page = wal[offset + 24:offset + FRAME_SIZE]
        state = _checksum(header[:8] + page, state, endian)
        if not number or state != struct.unpack(">II", header[16:24]):
            if not size and not any(
                    wal[off + 8:off + 16] == salt and any(wal[off + 4:off + 8])
                    for off in range(offset + FRAME_SIZE, 32 + total * FRAME_SIZE, FRAME_SIZE)):
                break
            raise SnapshotError("wal_frame_checksum_mismatch")
        _page_number(number)
        frames.append(WalFrame(number, size, page))
        if size:
            last_commit = index + 1
            database_pages = size
    validated = _verified + len(frames)
    return WalScan(WalReport(total, validated, last_commit, validated - last_commit,
                             total - validated, database_pages), tuple(frames))


def decrypt_snapshot(database: bytes, key: bytes, wal: bytes | None = None) -> Snapshot:
    """Verify all main pages and committed WAL pages; apply commits.

    wal=None means no WAL. An existing empty WAL may be passed as None by the
    caller after recording its zero size. Only complete frames are considered.
    Returns raw SQLite bytes, preserving the source header's WAL mode. A caller
    using sqlite3.deserialize may normalize bytes 18/19 to 1 in a separate
    in-memory copy, then use query_only and integrity_check before schema reads.
    """
    if not isinstance(database, bytes) or not database or len(database) % PAGE_SIZE:
        raise SnapshotError("invalid_database_length")
    salt = database[:16] if isinstance(key, bytes) and len(key) == 32 else None
    enc_key, salt, mac_key = _key_material(key, salt)
    explicit = len(key) == 48
    main_pages = len(database) // PAGE_SIZE
    if main_pages > MAX_PAGE:
        raise SnapshotError("invalid_database_length")
    pages = {}
    for number in range(1, main_pages + 1):
        start = (number - 1) * PAGE_SIZE
        pages[number] = _decrypt_authenticated(database[start:start + PAGE_SIZE],
                                               enc_key, salt, mac_key, number, explicit)
    if pages[1][16:18] != b"\x10\x00" or pages[1][20] != RESERVE_SIZE:
        raise SnapshotError("unsupported_sqlite_page_layout")
    data = b"".join(pages.values())
    if wal is None:
        return Snapshot(data, main_pages, None)
    return apply_wal(data, key, salt, wal, main_pages)


def apply_wal(base, key, salt, wal, main_pages, verified=0):
    enc_key, salt, mac_key = _key_material(key, salt)
    explicit = len(key) == 48
    scan = _scan_wal(wal, verified) if verified else parse_wal(wal)
    report = scan.report
    if report.committed_frames == verified:
        return Snapshot(base, main_pages, report)
    view = memoryview(base)
    pages = {i // PAGE_SIZE + 1: view[i:i + PAGE_SIZE] for i in range(0, len(base), PAGE_SIZE)}
    pending = {}
    for frame in scan.frames[:report.committed_frames - verified]:
        pending[frame.page_number] = _decrypt_authenticated(
            frame.data, enc_key, salt, mac_key, frame.page_number, explicit)
        if frame.database_pages:
            size = frame.database_pages
            # A validated commit is dense. Touch only the truncated tail and dirty pages.
            for number in range(size + 1, len(pages) + 1):
                del pages[number]
            for number, page in pending.items():
                if number <= size:
                    pages[number] = page
            pending.clear()
            # Positive unique keys, all <= size, so count==size proves no
            # holes. Check before allocating any size-controlled buffer.
            if len(pages) != size:
                raise SnapshotError("missing_committed_pages")
    data = b"".join(pages[number] for number in range(1, len(pages) + 1))
    return Snapshot(data, main_pages, report)
