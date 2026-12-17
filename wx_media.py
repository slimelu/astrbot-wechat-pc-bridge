"""Read, decrypt and materialize WeChat media."""

import asyncio
import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
from http.client import HTTPException
from io import BytesIO
import ipaddress
import json
import logging
import os
import re
import shutil
import sys
import subprocess
import tempfile
from pathlib import Path
import socket
import struct
import stat
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep, time
from uuid import uuid4
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener, url2pathname

import runtime
from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector
from aiohttp.resolver import ThreadedResolver
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from runtime import DATA, WindowsDPAPI
from wx_document import MAX_MP4_FILE_BYTES, MAX_MP4_BYTES, _verified_file, mp4_header, MAX_IMAGE_BYTES, image_file_bytes, _same_path
from wx_files import atomic_write

MAX_IMAGE = 15 * 1024 * 1024
MAX_VIDEO_COVER = 1024 * 1024
MAX_EMOTICON_PNG = 1024 * 1024
MAX_EMOTICON_CACHE = 256 * 1024 * 1024
MAX_EMOTICON_FILES = 3000
_FAKE_IP_EMOTICON_HOSTS = {"mmbiz.qpic.cn", "emoji.qpic.cn", "vweixinf.tc.qq.com", "wxapp.tc.qq.com"}
_EMOTICON_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")
EMOTICON_HOSTS = _FAKE_IP_EMOTICON_HOSTS
MAX_PIXELS = 25_000_000
WXGF_UNAVAILABLE = object()
_WXGF_CACHE = OrderedDict()
_WXGF_CACHE_LOCK = Lock()
_PIL_IMPORT_LOCK = Lock()
DAT_V1 = b"\x07\x08V1\x08\x07"
DAT_V2 = b"\x07\x08V2\x08\x07"
IMAGE_MAGIC = {
    b"\xff\xd8\xff": "jpg", b"\x89PNG\r\n\x1a\n": "png", b"GIF87a": "gif", b"GIF89a": "gif",
}


def image_ext(raw):
    for magic, ext in IMAGE_MAGIC.items():
        if raw.startswith(magic):
            return ext
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def ffmpeg_executable():
    if executable := shutil.which("ffmpeg"):
        return executable
    binaries = _media_site_packages() / "imageio_ffmpeg/binaries"
    return next(binaries.glob("ffmpeg-*.exe"), None)


def _wxgf_png(raw, *, timeout=4):
    if len(raw) > MAX_IMAGE_BYTES or not (executable := ffmpeg_executable()):
        return None
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = subprocess.run(
            [str(executable), "-loglevel", "error", "-max_pixels", str(2 * MAX_PIXELS),
             "-f", "hevc", "-i", "pipe:0", "-frames:v", "1",
             "-vf", "scale=w='min(iw,2048)':h='min(ih,2048)':force_original_aspect_ratio=decrease",
             "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, **options,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    png = result.stdout
    if result.returncode or not 24 <= len(png) <= MAX_IMAGE or not png.startswith(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        return None
    width, height = struct.unpack_from(">II", png, 16)
    return png if width and height and width * height <= MAX_PIXELS else None


def decrypt_dat(raw: bytes, aes_key: bytes | None, xor_key: int | None) -> tuple[bytes, str] | None:
    """Decrypt a local attachment and convert WeChat's HEVC stills to PNG."""
    decoded = _decrypt_dat(raw, aes_key, xor_key)
    if decoded and decoded[1] == "wxgf":
        png = _wxgf_png(decoded[0])
        return (png, "png") if png else None
    return decoded


def _xor(data, key):
    return data.translate(bytes(b ^ key for b in range(256)))


def _decrypt_dat(raw: bytes, aes_key: bytes | None, xor_key: int | None) -> tuple[bytes, str] | None:
    if xor_key is not None and not 0 <= xor_key <= 255:
        return None
    if raw.startswith((DAT_V1, DAT_V2)):
        key = b"cfcd208495d565ef" if raw.startswith(DAT_V1) else aes_key
        if len(raw) < 15 or key is None or len(key) != 16:
            return None
        a, x = struct.unpack_from("<II", raw, 6)
        end = 15 + a + (16 - a % 16)
        if end + x > len(raw) or (x and xor_key is None):
            return None
        cipher = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        padded = cipher.update(raw[15:end]) + cipher.finalize()
        pad = end - 15 - a
        if padded[a:] != bytes([pad]) * pad:
            return None
        tail = len(raw) - x
        plain = padded[:a] + raw[end:tail] + (_xor(raw[tail:], xor_key) if x else b"")
    else:
        if not raw:
            return None
        candidates = ([xor_key] if xor_key is not None else []) + [
            raw[0] ^ byte for byte in (0xFF, 0x89, ord("G"), ord("R"), ord("w"))
        ]
        for key in candidates:
            prefix = bytes(b ^ key for b in raw[:12])
            if ext := ("wxgf" if prefix.startswith(b"wxgf") else image_ext(prefix)):
                return _xor(raw, key), ext
        return None
    ext = "wxgf" if plain.startswith(b"wxgf") else image_ext(plain)
    return (plain, ext) if ext else None


def media_keys():
    """Read an optional provisioned key bundle for the current Windows user."""
    try:
        raw = (DATA / "media_keys.dpapi").read_bytes()
        if not raw.startswith(b"dpapi1:"):
            return {}
        keys = json.loads(WindowsDPAPI().unprotect(base64.b64decode(raw[7:], validate=True)))
        return keys if isinstance(keys, dict) else {}
    except (OSError, ValueError, RuntimeError):
        return {}


def _cache_dir(name):
    folder = DATA / "tmp" / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def cleanup_media():
    now = time()
    for name in ("inbound_media", "outbound_media", "inbound_voice"):
        cutoff = now - (12 if name == "inbound_media" else 1) * 3600
        try:
            with os.scandir(DATA / "tmp" / name) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                            os.unlink(entry.path)
                        elif (name == "outbound_media" and re.fullmatch("[0-9a-f]{32}", entry.name)
                              and entry.is_dir(follow_symlinks=False) and entry.stat().st_mtime < cutoff):
                            for child in Path(entry.path).iterdir():
                                if child.is_file():
                                    child.unlink()
                            os.rmdir(entry.path)
                    except OSError:
                        continue
        except FileNotFoundError:
            pass
        except OSError:
            logging.warning("临时图片目录清理失败")
    files = []
    try:
        with os.scandir(DATA / "tmp/emoticons") as entries:
            for entry in entries:
                if not entry.name.startswith("emoticon_") or not entry.name.endswith(".png"):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        files.append((info.st_mtime_ns, info.st_size, entry.path))
                except OSError:
                    continue
    except FileNotFoundError:
        return
    except OSError:
        logging.warning("表情缓存清理失败")
        return
    size, count = sum(item[1] for item in files), len(files)
    if count <= MAX_EMOTICON_FILES and size <= MAX_EMOTICON_CACHE:
        return
    for _, length, path in sorted(files):
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            continue
        size -= length
        count -= 1
        if count <= MAX_EMOTICON_FILES and size <= MAX_EMOTICON_CACHE:
            break


def _reuse_media(path):
    if not path.is_file() or path.is_symlink():
        return False
    try:
        os.utime(path)
    except (PermissionError, FileNotFoundError):
        return path.is_file()
    return True


def _store_image(plain, ext):
    folder = _cache_dir("inbound_media")
    out = folder / (hashlib.sha1(plain).hexdigest() + "." + ext)
    if not _reuse_media(out):
        atomic_write(out, plain, content_addressed=True)
    return out


def _bounded_image(raw, ext, *, verify=False):
    Image = _pil_image()
    try:
        image = Image.open(BytesIO(raw), formats=["JPEG", "PNG", "GIF", "BMP", "WEBP"])
    except OSError:
        # Preserve the existing native DAT magic check only for unrecognized headers.
        return (raw, ext) if ext != "bmp" and not verify and len(raw) <= MAX_IMAGE else None
    except (Image.DecompressionBombError, ValueError, SyntaxError):
        return None
    try:
        with image:
            pixels = image.width * image.height
            if pixels > 2 * MAX_PIXELS:
                return None
            if ext != "bmp" and len(raw) <= MAX_IMAGE and pixels <= MAX_PIXELS:
                if verify:
                    image.load()
                return raw, ext
            from PIL import ImageOps
            image = ImageOps.exif_transpose(image)
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            with _CappedBuffer(MAX_IMAGE) as output:
                if ext != "bmp" and "A" not in image.getbands() and "transparency" not in image.info:
                    image.convert("RGB").save(output, "JPEG", quality=90)
                    return output.getvalue(), "jpg"
                image.convert("RGBA").save(output, "PNG")
                return output.getvalue(), "png"
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        return None


def cache_image_file(account, metadata):
    try:
        raw = image_file_bytes(account, metadata)
        if raw and (ext := image_ext(raw) or ("bmp" if raw.startswith(b"BM") else None)):
            if decoded := _bounded_image(raw, ext, verify=True):
                return _store_image(*decoded)
    except (OSError, ValueError):
        pass
    return None


def cache_image(account, digest, hashes, created, keys, *, allow_thumb: bool = True, verify=False, deadline=float("inf")):
    try:
        aes = bytes.fromhex(keys.get("aes_key") or "")
    except (ValueError, TypeError):
        aes = None
    xor = keys.get("xor_key")
    if not isinstance(xor, int) or not 0 <= xor <= 255:
        xor = None
    try:
        month = datetime.fromtimestamp(created).replace(day=1)
        months = [d.strftime("%Y-%m") for d in (month, month - timedelta(days=1), month + timedelta(days=32))]
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    wxgf_failed = False
    for variant, suffix in (("hd", "_h.dat"), ("normal", ".dat"), ("thumb", "_t.dat")):
        if variant == "thumb" and not allow_thumb and not wxgf_failed:
            break
        for date, md5 in ((date, md5) for date in months for md5 in hashes):
            if monotonic() >= deadline:
                return None
            path = account / "msg/attach" / digest / date / "Img" / (md5 + suffix)
            try:
                with path.open("rb") as src:
                    if verify and not _same_path(src, path):
                        continue
                    stat = os.fstat(src.fileno())
                    if stat.st_size > MAX_IMAGE_BYTES:
                        continue
                    stamp = stat.st_size, stat.st_mtime_ns, stat.st_ino
                    cache_key = path, DATA, aes, xor
                    with _WXGF_CACHE_LOCK:
                        cached = _WXGF_CACHE.get(cache_key)
                        if cached is not None:
                            _WXGF_CACHE.move_to_end(cache_key)
                    if cached is not None and cached[0] == stamp and _reuse_media(cached[1]):
                        return cached[1]
                    raw = src.read(MAX_IMAGE_BYTES + 1)
                    if len(raw) > MAX_IMAGE_BYTES or not (decoded := _decrypt_dat(raw, aes, xor)):
                        continue
                    plain, ext = decoded
                    if ext == "wxgf":
                        latest = os.fstat(src.fileno())
                        if stamp != (latest.st_size, latest.st_mtime_ns, latest.st_ino):
                            continue
                transcoded = ext == "wxgf"
                if transcoded:
                    if deadline == float("inf"):
                        plain = _wxgf_png(plain)
                    else:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            return None
                        plain = _wxgf_png(plain, timeout=min(4, remaining))
                    if not plain:
                        if variant != "thumb" and (not ffmpeg_executable() or time() - stat.st_mtime >= 2):
                            wxgf_failed = True
                        continue
                    ext = "png"
                elif decoded := _bounded_image(plain, ext, verify=verify):
                    plain, ext = decoded
                else:
                    continue
                out = _store_image(plain, ext)
                if transcoded:
                    with _WXGF_CACHE_LOCK:
                        _WXGF_CACHE[cache_key] = stamp, out
                        _WXGF_CACHE.move_to_end(cache_key)
                        if len(_WXGF_CACHE) > 256:
                            _WXGF_CACHE.popitem(last=False)
                if logging.getLogger().isEnabledFor(logging.INFO):
                    try:
                        from PIL import Image
                        with Image.open(BytesIO(plain)) as image:
                            dimensions = f"{image.width}x{image.height}"
                    except Exception:
                        # Optional diagnostics must not discard the cached image.
                        dimensions = "unknown"
                    logging.info("微信图片缓存 variant=%s dimensions=%s bytes=%d", variant, dimensions, len(plain))
                return out
            except (ImportError, OSError, ValueError):
                continue
    return WXGF_UNAVAILABLE if wxgf_failed else None


_mp4_lock = Lock()
_mp4_cache = OrderedDict()


def _run_video(args, *, timeout, stop, **kwargs):
    if stop is None:
        return subprocess.run(args, timeout=timeout, **kwargs)
    end = monotonic() + timeout
    if stop.is_set() or timeout <= 0:
        raise subprocess.TimeoutExpired(args, timeout)
    with subprocess.Popen(args, **kwargs) as proc:
        try:
            while not stop.is_set() and (remaining := end - monotonic()) > 0:
                try:
                    out, err = proc.communicate(timeout=min(0.5, remaining))
                    return subprocess.CompletedProcess(args, proc.returncode, out, err)
                except subprocess.TimeoutExpired:
                    continue
            raise subprocess.TimeoutExpired(args, timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def _compact_mp4(src, folder, deadline=float("inf"), stop=None):
    """Decode the verified source read-only. Keep the original timeline and optional audio."""
    exe = ffmpeg_executable()
    if not exe or deadline - monotonic() < 135:
        return None
    with tempfile.TemporaryDirectory(dir=folder) as work:
        dst = Path(work) / "out.mp4"
        timeout = max(120, src.stat().st_size // (1024**2) * 3)
        try:
            # The bundled ffmpeg also reports duration when no ffprobe is installed.
            probe = _run_video([str(exe), "-nostdin", "-hide_banner", "-protocol_whitelist", "file",
                                    "-f", "mov", "-enable_drefs", "0", "-i", str(src)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   timeout=15, stop=stop, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            match = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", probe.stderr)
            if not match:
                return None
            hours, minutes, seconds = map(float, match.groups())
            duration = hours * 3600 + minutes * 60 + seconds
            if duration <= 0:
                return None
            bitrate = int(MAX_MP4_BYTES * 7.2 / duration / 1000) - 96
            if bitrate <= 0:
                return None
            result = _run_video([
                str(exe), "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
                "-xerror", "-f", "mov", "-enable_drefs", "0", "-max_pixels", "16777216", "-threads", "2",
                "-i", str(src), "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1",
                "-map_chapters", "-1", "-filter_threads", "1", "-vf",
                "fps=15,scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-threads", "2",
                "-crf", "22", "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate * 2}k",
                "-c:a", "aac", "-ac", "2", "-b:a", "96k", str(dst)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=min(timeout, deadline - monotonic()), stop=stop, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode or not 16 <= dst.stat().st_size < MAX_MP4_BYTES:
            return None
        data = dst.read_bytes()
        return data if mp4_header(data[:16], len(data)) else None


def cache_pending_mp4(account, metadata, *, deadline=float("inf"), native_created=None, stop=None):
    # A DB row often precedes the completed file by several seconds.
    native = native_created is not None
    created = native_created if native else metadata["created"]
    waiting = min(deadline, monotonic() + min(12, max(0, created + 12 - time())))
    while True:
        if monotonic() >= deadline or stop is not None and stop.is_set():
            return metadata if native else None
        if not _mp4_lock.acquire(timeout=min(0.5, max(0, deadline - monotonic()))):
            continue
        try:
            if native:
                path = local_video(account, metadata, limit=MAX_MP4_FILE_BYTES)
                if path:
                    size = path.stat().st_size
                    if size >= metadata.get("size", 0):
                        if size <= MAX_MP4_BYTES:
                            return metadata
                        if size <= MAX_MP4_FILE_BYTES:
                            clip = _store_mp4(path, size, deadline, stop=stop)
                            if clip:
                                return dict(metadata, paths=clip["paths"], size=clip["size"])
                        return metadata
            else:
                match = _verified_file(account, metadata["title"], metadata["created"], metadata["size"],
                                       metadata["md5"], video=True)
                if match:
                    return _store_mp4(match[0], metadata["size"], deadline, metadata["md5"], stop)
        except (OSError, ValueError, RuntimeError):
            logging.info("微信 MP4 校验或转码失败")
            return metadata if native else None
        finally:
            _mp4_lock.release()
        if monotonic() >= waiting:
            return metadata if native else None
        sleep(0.5)


def _store_mp4(path, size, deadline, expected_md5=None, stop=None):
    # Deny writes and replacement throughout validation and both ffmpeg opens.
    import msvcrt
    import win32file
    try:
        handle = win32file.CreateFile(str(path), win32file.GENERIC_READ, win32file.FILE_SHARE_READ,
                                      None, win32file.OPEN_EXISTING, 0, None)
    except win32file.error:
        return None
    try:
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
    except BaseException:
        handle.Close()
        raise
    handle.Detach()
    try:
        source = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with source as stream:
        if (path.resolve(strict=True) != path or not _same_path(stream, path)
                or path.stat().st_nlink != 1 or path.stat().st_size != size
                or not mp4_header(stream.read(16), size)):
            return None
        stream.seek(0)
        sha = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False) if expected_md5 else None
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
            if md5:
                md5.update(chunk)
        if stream.tell() != size or md5 and md5.hexdigest() != expected_md5.lower():
            return None
        return _cache_verified_mp4(path, stream, size, sha.hexdigest(), deadline, stop)


def _cache_verified_mp4(path, stream, size, digest, deadline, stop):
    folder = _cache_dir("inbound_media")
    key = folder, digest
    cached = _mp4_cache.get(key)
    if cached and _reuse_media(cached):
        return dict(paths=[str(cached)], size=cached.stat().st_size, cover=None, duration=0)
    if folder.resolve(strict=True) != folder:
        return None
    if size > MAX_MP4_BYTES:
        if shutil.disk_usage(folder).free < MAX_MP4_BYTES + 256 * 1024**2:
            return None
        raw = _compact_mp4(path, folder, deadline, stop)
        if not raw:
            raise ValueError("MP4 compression failed")
    else:
        stream.seek(0)
        raw = stream.read(size)
    target = folder / (hashlib.sha256(raw).hexdigest() + ".mp4")
    if target.is_symlink() or target.exists() and target.stat().st_nlink != 1:
        return None
    if not _reuse_media(target):
        used = sum(p.stat().st_size for p in folder.glob("*.mp4") if not p.is_symlink())
        if used + len(raw) > 512 * 1024**2 or shutil.disk_usage(folder).free < len(raw) + 256 * 1024**2:
            return None
        atomic_write(target, raw, content_addressed=True)
    _mp4_cache[key] = target
    if len(_mp4_cache) > 128:
        _mp4_cache.popitem(last=False)
    return dict(paths=[str(target)], size=len(raw), cover=None, duration=0)


def local_video(account, info, *, limit=MAX_MP4_BYTES):
    for value in info.get("paths", ())[:8]:
        path = Path(value)
        inbound = (path.parent == DATA / "tmp/inbound_media" and re.fullmatch(r"[0-9a-f]{64}\.mp4", path.name))
        if not inbound and not (path.parent.parent == account / "msg/video"
                                and re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", path.parent.name)
                                and re.fullmatch(r"[0-9a-f]{32}(?:_raw)?\.mp4", path.name)):
            continue
        try:
            if not path.is_file() or path.resolve(strict=True) != path:
                continue
            st = path.stat()
            if st.st_nlink != 1 or not 16 <= st.st_size <= limit:
                continue
            with path.open("rb") as stream:
                if _same_path(stream, path) and mp4_header(stream.read(16), st.st_size):
                    return path
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def video_files(account, hashes, created, *, include_cover=True):
    """Locate the local cache by message month without opening the video."""
    try:
        month = datetime.fromtimestamp(created).strftime("%Y-%m")
    except (OSError, ValueError, TypeError, OverflowError):
        return [], None
    folder = account / "msg/video" / month
    paths, cover = [], None
    for digest in hashes:
        if not re.fullmatch("[a-f0-9]{32}", digest):
            continue
        paths.extend(str(folder / (digest + suffix)) for suffix in (".mp4", "_raw.mp4"))
        if not include_cover or cover is not None:
            continue
        source = folder / (digest + "_thumb.jpg")
        try:
            if source.resolve(strict=True) != source or source.stat().st_nlink != 1:
                continue
            with source.open("rb") as stream:
                if not _same_path(stream, source):
                    continue
                raw = stream.read(MAX_VIDEO_COVER + 1)
            if len(raw) > MAX_VIDEO_COVER or image_ext(raw) != "jpg":
                continue
            target = _cache_dir("inbound_media") / (hashlib.sha256(raw).hexdigest() + "_thumb.jpg")
            if target.parent.resolve() != target.parent or target.is_symlink() or (
                    target.exists() and target.stat().st_nlink != 1):
                continue
            if not _reuse_media(target):
                atomic_write(target, raw, content_addressed=True)
            cover = str(target)
        except (OSError, RuntimeError, ValueError):
            continue
    return paths, cover


def emoticon_payloads(raw, aeskey, length, *, require_decryption=False):
    if image_ext(raw):
        if not require_decryption:
            yield raw
        return
    try:
        key = bytes.fromhex(aeskey) if isinstance(aeskey, str) else aeskey
    except ValueError:
        return
    if not isinstance(key, bytes) or len(key) != 16 or not raw or len(raw) % 16:
        return
    try:
        size = int(length or 0)
    except (TypeError, ValueError):
        size = 0
    for mode in (modes.CBC(key), modes.CBC(bytes(16)), modes.ECB()):
        cipher = Cipher(algorithms.AES(key), mode).decryptor()
        plain = cipher.update(raw) + cipher.finalize()
        if not image_ext(plain):
            continue
        if 0 < size <= len(plain):
            yield plain[:size]
        pad = plain[-1]
        if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
            yield plain[:-pad]
        yield plain


def cached_emoticon_path(digest):
    if not re.fullmatch(r"[0-9a-fA-F]{32}", digest):
        return None
    out = DATA / "tmp/emoticons" / f"emoticon_{digest.lower()}.png"
    try:
        info = out.stat()
        if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_EMOTICON_PNG and _reuse_media(out):
            return out
    except OSError:
        pass
    return None


# A cancelled download may leave getaddrinfo running after its loop closes.
_dns_slots = BoundedSemaphore(4)


class _DownloadExecutor(ThreadPoolExecutor):
    def submit(self, fn, /, *args, **kwargs):
        if not _dns_slots.acquire(blocking=False):
            raise OSError("CDN resolver busy")
        try:
            job = super().submit(fn, *args, **kwargs)
        except BaseException:
            _dns_slots.release()
            raise
        job.add_done_callback(lambda _: _dns_slots.release())
        return job


class _EmoticonResolver(ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        results = await super().resolve(host, port, family)
        allow_fake_ip = host.lower() in _FAKE_IP_EMOTICON_HOSTS
        public = []
        for item in results:
            address = ipaddress.ip_address(item["host"])
            if (address.is_global and not address.is_multicast
                    or allow_fake_ip and address in _EMOTICON_FAKE_IP):
                public.append(item)
        if not public:
            raise OSError("no public CDN address")
        return public


async def download_emoticon(urls, keys, length, digest):
    """Try known CDN hosts within one shared deadline."""
    try:
        async with asyncio.timeout(2.9), ClientSession(
            connector=TCPConnector(resolver=_EmoticonResolver()), trust_env=False,
            auto_decompress=False, timeout=ClientTimeout(total=1.15),
        ) as session:
            for url in dict.fromkeys(filter(None, urls)):
                try:
                    parsed = urlsplit(url)
                    if (parsed.scheme not in {"http", "https"} or parsed.hostname not in EMOTICON_HOSTS
                            or parsed.username is not None or parsed.password is not None
                            or parsed.port not in {None, 80, 443} or len(url) > 4096):
                        continue
                    scheme = "http" if parsed.scheme == "http" and parsed.hostname == "vweixinf.tc.qq.com" else "https"
                    endpoint = urlunsplit((scheme, parsed.hostname, parsed.path, parsed.query, ""))
                    async with session.get(endpoint, allow_redirects=False) as response:
                        if response.status != 200 or (response.content_length or 0) > MAX_IMAGE:
                            continue
                        raw = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            raw.extend(chunk)
                            if len(raw) > MAX_IMAGE:
                                break
                        if len(raw) > MAX_IMAGE:
                            continue
                        require_decryption = scheme == "http" and hashlib.md5(raw).hexdigest() != digest.lower()
                        if png := emoticon_png(bytes(raw), keys, length,
                                               require_decryption=require_decryption):
                            return png
                except (ClientError, OSError, ValueError):
                    continue
    except TimeoutError:
        pass
    return None


def emoticon_png(raw, keys, length, *, require_decryption=False):
    for key in keys:
        for data in emoticon_payloads(raw, key, length, require_decryption=require_decryption):
            try:
                return webp_png(data, white_background=True)
            except (ImportError, OSError, ValueError, SyntaxError, EOFError):
                continue
    return None


def cache_emoticon(account, digest, aeskey, length, *, urls=(), load_db=None):
    if not re.fullmatch(r"[0-9a-fA-F]{32}", digest):
        return None
    digest = digest.lower()
    if out := cached_emoticon_path(digest):
        return out
    try:
        out = _cache_dir("emoticons") / f"emoticon_{digest}.png"
        suffix = Path(digest[:2]) / digest
        candidates = (account / "cache").glob(f"*/Emoticon/{suffix.as_posix()}")
        failed = []
        png = None
        for path in (*candidates, account / "business/emoticon" / suffix):
            try:
                with path.open("rb") as src:
                    raw = src.read(MAX_IMAGE + 1)
            except OSError:
                continue
            if len(raw) > MAX_IMAGE:
                continue
            if png := emoticon_png(raw, (aeskey,), length):
                break
            failed.append(path)
        if not png:
            db_key, *db_urls = load_db(digest) if load_db else (None,)
            if db_key and db_key != aeskey:
                for path in failed:
                    try:
                        with path.open("rb") as src:
                            raw = src.read(MAX_IMAGE + 1)
                    except OSError:
                        continue
                    if len(raw) <= MAX_IMAGE and (png := emoticon_png(raw, (db_key,), length)):
                        break
            if not png and (urls or db_urls):
                # Closing this worker's event loop does not wait for a stalled OS DNS lookup.
                with closing(asyncio.new_event_loop()) as loop:
                    loop.set_default_executor(_DownloadExecutor(max_workers=2, thread_name_prefix="wx-cdn"))
                    png = loop.run_until_complete(download_emoticon((*urls, *db_urls), (aeskey, db_key), length, digest))
        if png:
            atomic_write(out, png, content_addressed=True)
            return out
    except OSError:
        logging.warning("微信动画表情本地缓存不可用")
    return None


def _check_public_url(url):
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("unsupported url")
    infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                               proto=socket.IPPROTO_TCP)
    if not infos:
        raise ValueError("unresolved host")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                or addr.is_reserved or addr.is_unspecified):
            raise ValueError("non-public address blocked")


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        _check_public_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _download(url):
    _check_public_url(url)
    end = monotonic() + 5
    raw = bytearray()
    opener = build_opener(ProxyHandler({}), _SafeRedirect)
    with opener.open(url, timeout=3) as response:
        while len(raw) <= MAX_IMAGE:
            if monotonic() >= end:
                raise TimeoutError("image download")
            part = response.read(min(65536, MAX_IMAGE + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
    return bytes(raw)


def materialize_attachment(path, kind, temp):
    """Copy only a verified local file. Never hand an upstream path to the desktop."""
    folder = DATA / "tmp/outbound_media"
    if kind not in {"file", "video"} or path.parent not in (temp, folder) or path.is_reserved():
        raise ValueError("untrusted file")
    ext = path.suffix.lower()
    video = kind == "video"
    if ext not in ({".mp4"} if video else {".txt", ".md", ".csv", ".docx", ".pdf", ".xlsx", ".pptx"}):
        raise ValueError("unsupported file type")
    limit = MAX_MP4_BYTES if video else 20 * 1024**2
    for parent in (path.parent, DATA, DATA / "tmp", folder):
        if parent.resolve() != parent:
            raise ValueError("redirected folder")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("invalid attachment")
    with path.open("rb") as src:
        if not _same_path(src, path) or not os.path.samestat(info, os.fstat(src.fileno())):
            raise ValueError("file changed")
        raw = src.read(limit + 1)
    if len(raw) != info.st_size or video and not mp4_header(raw[:16], len(raw)):
        raise ValueError("invalid attachment bytes")
    directory = _cache_dir("outbound_media") / uuid4().hex
    directory.mkdir()
    dest = directory / re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", path.name)
    with dest.open("xb") as out:
        out.write(raw)
    return [dest]


def materialize_images(sources):
    paths = []
    for source in sources[:2]:
        try:
            if source.startswith("base64://"):
                payload = source[9:]
                if len(payload) > 4 * ((MAX_IMAGE + 2) // 3):
                    continue
                raw = base64.b64decode(payload, validate=True)
            else:
                url = urlsplit(source)
                if url.scheme.lower() in ("http", "https"):
                    raw = _download(source)
                else:
                    if url.scheme == "file":
                        if url.netloc and url.netloc.lower() != "localhost":
                            continue
                        source = url2pathname(url.path)
                    elif url.scheme and len(url.scheme) > 1:
                        continue
                    candidate = Path(source)
                    if source.startswith("\\\\") or candidate.drive.startswith("\\\\"):
                        continue
                    with candidate.open("rb") as handle:
                        raw = handle.read(MAX_IMAGE + 1)
            if len(raw) > MAX_IMAGE:
                continue
            ext = image_ext(raw) or ("bmp" if raw.startswith(b"BM") else None)
            if ext == "bmp":
                if not (converted := _bounded_image(raw, ext, verify=True)):
                    continue
                raw, ext = converted
            if ext == "webp":
                raw = webp_png(raw)
                ext = "png"
            if ext:
                path = _cache_dir("outbound_media") / (uuid4().hex + "." + ext)
                path.write_bytes(raw)
                paths.append(path)
        except (OSError, ValueError, ImportError, HTTPException):
            logging.info("已跳过不可用的微信群图片")
    return paths


class _CappedBuffer(BytesIO):
    def __init__(self, limit):
        super().__init__()
        self.limit = limit

    def write(self, b):
        if self.tell() + len(b) > self.limit:
            raise ValueError("converted image too large")
        return super().write(b)


def _media_python():
    root = Path(__file__).resolve().parent
    for value in (runtime.MEDIA_PYTHON, os.environ.get("WECHAT_BRIDGE_MEDIA_PYTHON")):
        if value:
            candidate = root / value
            if candidate.is_file():
                return candidate
    return Path(sys.executable)


def _media_site_packages():
    prefix = _media_python().parent
    if prefix.name.lower() == "scripts":
        prefix = prefix.parent
    return prefix / "Lib/site-packages"


def _pil_image():
    try:
        from PIL import Image
    except ImportError:
        # Serialize the optional fallback only. Normal conversions never touch sys.path.
        with _PIL_IMPORT_LOCK:
            packages = _media_site_packages()
            path = str(packages)
            if not packages.is_dir() or path in sys.path:
                raise
            sys.path.append(path)
            try:
                from PIL import Image
            finally:
                sys.path.remove(path)
    return Image


def webp_png(raw, *, white_background=False):
    Image = _pil_image()
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("image dimensions too large")
            with _CappedBuffer(MAX_EMOTICON_PNG if white_background else MAX_IMAGE) as out:
                if white_background:
                    with image.convert("RGBA") as frame:
                        frame.thumbnail((512, 512), Image.Resampling.LANCZOS)
                        with Image.new("RGB", frame.size, "white") as white:
                            white.paste(frame, mask=frame.getchannel("A"))
                            white.save(out, format="PNG")
                else:
                    image.save(out, format="PNG")
                return out.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError("image dimensions too large") from exc
