"""Locate and extract an account's already downloaded WeChat attachment."""

from datetime import datetime, timedelta
import hashlib
from itertools import chain
import os
from io import BytesIO
import json
from pathlib import Path, PureWindowsPath
import re
import sys
from time import monotonic, sleep
import xml.etree.ElementTree as ET
from zipfile import ZipFile


SUFFIXES = set(".txt .md .csv .tsv .json .yaml .yml .log .ini .py .js .ts .html .xml .pdf .docx .xlsx".split())
OWNER_DOCUMENT_SUFFIXES = frozenset({".pdf", ".docx", ".xlsx", ".xls", ".txt", ".md", ".csv", ".pptx"})
SUFFIXES.update(OWNER_DOCUMENT_SUFFIXES)
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
MAX_MP4_BYTES = 48 * 1024**2
MAX_MP4_FILE_BYTES = 200 * 1024**2
MAX_IMAGE_BYTES = 25 * 1024**2
MAX_BYTES = 20 * 1024**2
MAX_CHARS = 10_000
NOT_DOWNLOADED = "微信本地暂未落盘该附件"


def valid_title(title):
    return (isinstance(title, str) and 0 < len(title) <= 255
            and PureWindowsPath(title).name == title and not re.search(r'[:<>"|?*\x00-\x1f]', title)
            and not PureWindowsPath(title).is_reserved()
            and (Path(title).suffix.lower() in SUFFIXES or title.lower().endswith(IMAGE_SUFFIXES + (".mp4",))))


def is_supported_document(title, size, md5, *, image=False):
    limit = MAX_IMAGE_BYTES if image else MAX_BYTES
    return (valid_title(title) and Path(title).suffix.lower() in (IMAGE_SUFFIXES if image else SUFFIXES)
            and type(size) is int and 0 < size <= limit
            and isinstance(md5, str) and bool(re.fullmatch(r"[a-fA-F0-9]{32}", md5)))


def _same_path(stream, candidate):
    if candidate.is_symlink():
        return False
    candidate = candidate.resolve(strict=True)
    if os.name != "nt":
        opened, current = os.fstat(stream.fileno()), candidate.stat()
        return os.path.samestat(opened, current)

    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    final_name = kernel.GetFinalPathNameByHandleW
    final_name.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_name.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = final_name(msvcrt.get_osfhandle(stream.fileno()), buffer, len(buffer), 0)
    if not 0 < length < len(buffer):
        return False
    path = buffer.value
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    return Path(path) == candidate


def _verified_file(account, title, created, size, md5, *, image=False, video=False):
    if video:
        if not (valid_title(title) and title.lower().endswith(".mp4")
                and type(size) is int and 16 <= size <= MAX_MP4_FILE_BYTES
                and isinstance(md5, str) and re.fullmatch("[0-9a-fA-F]{32}", md5)):
            return None
    elif not is_supported_document(title, size, md5, image=image):
        return None
    try:
        root = (account / "msg" / "file").resolve(strict=True)
        if video and root != account / "msg/file":
            return None
        instant = datetime.fromtimestamp(created)
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    original = Path(title)
    numbered = re.compile(re.escape(original.stem) + r"\s*\(\d+\)" + re.escape(original.suffix), re.I)
    for month in dict.fromkeys((instant + timedelta(days=d)).strftime("%Y-%m") for d in (0, -1, 1)):
        folder = root / month
        try:
            if not folder.is_dir():
                continue
            candidates = chain((folder / title,), (p for p in folder.iterdir() if numbered.fullmatch(p.name)))
            for path in candidates:
                try:
                    if not path.is_file() or path.stat().st_size != size:
                        continue
                    if video and (path.resolve(strict=True) != path or path.stat().st_nlink != 1):
                        continue
                    with path.open("rb") as stream:
                        if not _same_path(stream, path):
                            continue
                        if video and not mp4_header(stream.read(16), size):
                            continue
                        stream.seek(0)
                        if video:
                            digest = hashlib.md5(usedforsecurity=False)
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                digest.update(chunk)
                                if stream.tell() > size:
                                    break
                            if stream.tell() == size and digest.hexdigest() == md5.lower():
                                return path, None
                            continue
                        data = stream.read(size + 1)
                    if len(data) == size and hashlib.md5(data, usedforsecurity=False).hexdigest() == md5.lower():
                        return path, data
                except (OSError, ValueError):
                    continue
        except OSError:
            continue
    return None


def mp4_header(header, size):
    return (len(header) == 16 and 16 <= int.from_bytes(header[:4], "big") <= size
            and header[4:8] == b"ftyp" and header[8:12] in
            (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"MSNV"))


def image_file_bytes(account, metadata):
    title, size, digest = metadata["title"], metadata["size"], metadata["md5"]
    args = account, title, metadata["created"], size, digest
    match = _verified_file(*args, image=True)
    if not match and is_supported_document(title, size, digest, image=True):
        # The media worker may see metadata several seconds before the original lands.
        for _ in range(8):
            sleep(0.4)
            match = _verified_file(*args, image=True)
            if match:
                break
    return match[1] if match else None


def find_document(account, title, created, size, md5):
    match = _verified_file(account, title, created, size, md5)
    return match[0] if match else None


def _office_text(suffix, raw):
    with ZipFile(BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) > 1024 or sum(item.file_size for item in members) > 48 * 1024**2:
            raise ValueError("Office archive exceeds limits")
        for item in members:
            if item.filename.lower().endswith((".xml", ".rels")):
                data = archive.read(item)
                if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b|\x00", data, re.I):
                    raise ValueError("Unsafe Office XML")
        if suffix == ".docx":
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            root = ET.fromstring(archive.read("word/document.xml"))
            for para in root.iter(ns + "p"):
                yield "".join(node.text or "" for node in para.iter(ns + "t"))
            return
    from openpyxl import load_workbook

    book = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in book:
            yield f"[{sheet.title}]"
            for row in sheet.iter_rows(values_only=True, max_row=1000, max_col=64):
                if any(value is not None for value in row):
                    yield "\t".join("" if value is None else str(value) for value in row).rstrip("\t")
    finally:
        book.close()


def extract_text(title, raw):
    suffix = Path(title).suffix.lower()
    if suffix in {".xls", ".pptx"}:
        return "请通过文档阅读工具读取该附件。"
    if suffix == ".pdf":
        from pypdf import PdfReader

        pdf = PdfReader(BytesIO(raw))
        sections = (page.extract_text() or "" for page in pdf.pages[:40])
    elif suffix in {".docx", ".xlsx"}:
        sections = _office_text(suffix, raw)
    else:
        for encoding in ("utf-8-sig", "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "gb18030"):
            try:
                return raw.decode(encoding)[:MAX_CHARS]
            except UnicodeError:
                continue
        return raw.decode("utf-8", errors="replace")[:MAX_CHARS]
    chunks, remaining = [], MAX_CHARS
    try:
        for section in sections:
            if not section:
                continue
            chunks.append(section[:remaining])
            remaining -= len(chunks[-1]) + 1
            if remaining <= 0:
                break
    finally:
        sections.close()
    return "\n".join(chunks)


def read_attachment(account, metadata, *, wait=5.5):
    title, size, created, digest = (metadata.get(key) for key in ("title", "size", "created", "md5"))
    if type(size) is int and size > MAX_BYTES:
        return "文件超过 20MB 微信自动下载上限，本地尚未下载"
    if not is_supported_document(title, size, digest):
        return NOT_DOWNLOADED
    deadline = monotonic() + wait
    while True:
        match = _verified_file(account, title, created, size, digest)
        if match:
            return extract_text(title, match[1]).strip() or "附件中没有可提取的文本"
        remaining = deadline - monotonic()
        if remaining <= 0:
            return NOT_DOWNLOADED
        sleep(min(0.5, remaining))


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin.buffer)
        output = read_attachment(Path(payload["account"]), payload["metadata"])
        sys.stdout.buffer.write(output.encode("utf-8"))
    except Exception:
        sys.stdout.buffer.write("微信附件暂无法提取文本".encode("utf-8"))
