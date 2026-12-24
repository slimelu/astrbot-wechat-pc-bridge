"""Load one voice row from a scoped media snapshot and decode with pysilk."""

from contextlib import ExitStack
from io import BytesIO
from itertools import chain
import base64
import ctypes as c
from ctypes import wintypes as w
import logging
import subprocess
from threading import Lock
from time import monotonic, sleep
from uuid import UUID
from typing import NamedTuple
import re
import sqlite3
import sys
import wave


MAX_SILK = 512 * 1024
HEADER = b"#!SILK_V3"


def voice_row(db, chat, server):
    columns = {row[1] for row in db.execute("PRAGMA table_info(Name2Id)")}
    field = next((name for name in ("user_name", "name", "username") if name in columns), None)
    if field is None:
        return None
    row = db.execute(f"""SELECT v.voice_data FROM VoiceInfo v
        JOIN Name2Id n ON n.rowid=v.chat_name_id
        WHERE n.{field}=? AND v.svr_id=? AND length(v.voice_data) BETWEEN 1 AND ?
        LIMIT 1""", (chat, server, MAX_SILK)).fetchone()
    return row[0] if row else None


def find_voice(reader, chat, server):
    from wx_crypto.reader_snapshot import fingerprint, snapshot

    if type(server) is not int or server <= 0:
        return None
    root, keys = reader.root, reader.refresh_keys()
    for name in sorted(keys):
        if not re.fullmatch(r"message/media_[0-9]+\.db", name):
            continue
        try:
            stamp = tuple(fingerprint(root / (name + suffix)) for suffix in ("", "-wal"))
            if stamp[0] is not None:
                with snapshot(root, name, keys, stamp) as db:
                    if raw := voice_row(db, chat, server):
                        return raw
        except (OSError, ValueError, sqlite3.Error):
            continue
    return None


def wav_bytes(raw):
    import pysilk

    raw = raw.removeprefix(b"\x02")
    if not raw.startswith(HEADER) or len(raw) > MAX_SILK:
        raise ValueError("invalid silk")
    pcm = BytesIO()
    pysilk.decode(BytesIO(raw), pcm, 16000)
    if not pcm.tell() or pcm.tell() > 16000 * 2 * 120:
        raise ValueError("invalid audio length")
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.getvalue())
    return output.getvalue()


VOICE_MIN_SEC = 1.2
VOICE_MAX_SEC = 55.0
MAX_VOICE_BYTES = 16 * 1024 * 1024


class VoiceGateDeferred(RuntimeError):
    """Voice was deferred or interrupted, with an explicit fallback decision."""

    def __init__(self, reason, *, allow_text_fallback=True):
        super().__init__(reason)
        self.allow_text_fallback = allow_text_fallback


class VoiceDevice(NamedTuple):
    index: int
    endpoint: str
    rate: int = 48000
    channels: int = 2
    driver: str = ""
    capture_endpoint: str = ""


def voice_source(source):
    if not isinstance(source, str) or not source.startswith("base64://"):
        raise VoiceGateDeferred("voice_source_unavailable")
    encoded = source[9:]
    if len(encoded) > (MAX_VOICE_BYTES + 2) // 3 * 4:
        raise VoiceGateDeferred("voice_too_long")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise VoiceGateDeferred("voice_source_unavailable") from exc
    if len(raw) > MAX_VOICE_BYTES:
        raise VoiceGateDeferred("voice_too_long")
    return raw


def _wav_is_mono(header):
    try:
        with wave.open(BytesIO(header)) as wav:
            return wav.getnchannels() == 1
    except (EOFError, wave.Error, RuntimeError, OSError):
        return None


def load_voice_pcm(raw, config=None, *, rate=24000, channels=1, timeout=10):
    deadline = monotonic() + timeout
    from wx_media import ffmpeg_executable

    executable = ffmpeg_executable()
    if not executable:
        raise VoiceGateDeferred("voice_source_unavailable") from None
    command = [executable, "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0",
               "-vn", "-sn", "-dn"]
    options = dict(input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    filters = []
    if channels == 2:
        mono = _wav_is_mono(raw) if raw.startswith(b"RIFF") else None
        if mono is None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise VoiceGateDeferred("voice_source_unavailable")
            try:
                header = subprocess.run(
                    command + ["-frames:a", "1", "-c:a", "pcm_s16le", "-f", "wav", "pipe:1"],
                    timeout=min(1.5, remaining), **options,
                ).stdout
                mono = _wav_is_mono(header) is True
            except (OSError, subprocess.SubprocessError):
                mono = False
        # Mix and resample before limiting so neither can create peaks afterwards.
        layout = "mono" if mono else "stereo"
        chain = (f"aresample={rate}:ochl={layout},highpass=f=80,lowpass=f=5500:p=2,"
                 "acompressor=threshold=0.25:ratio=1.4:attack=8:release=100,"
                 "alimiter=limit=0.8:level=0:latency=1")
        if mono:
            chain += ",pan=stereo|c0=c0|c1=c0"
        filters = ["-af", chain]
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise VoiceGateDeferred("voice_source_unavailable")
    try:
        result = subprocess.run(
            command + filters + ["-ac", str(channels), "-ar", str(rate),
                                 "-t", str(VOICE_MAX_SEC + 0.1), "-f", "s16le", "pipe:1"],
            timeout=remaining, **options,
        )
        pcm = result.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise VoiceGateDeferred("voice_source_unavailable") from exc
    if not pcm:
        raise VoiceGateDeferred("voice_source_unavailable")
    bytes_per_second = rate * channels * 2
    if len(pcm) > VOICE_MAX_SEC * bytes_per_second:
        raise VoiceGateDeferred("voice_too_long")
    if channels == 2 and len(pcm) % 8 == 4:
        pcm += bytes(4)  # Add one silent stereo frame for 8-byte alignment.
    pcm = pcm.ljust(round(VOICE_MIN_SEC * bytes_per_second), b"\0")
    return pcm, len(pcm) / bytes_per_second


def _wave_endpoint(winmm, direction, index):
    # mmddk.h: query the MMDevice endpoint ID without opening an audio stream.
    message = getattr(winmm, f"wave{direction}Message")
    size = w.DWORD()
    if message(c.c_void_p(index), 0x0812, c.byref(size), 0) or not 2 <= size.value <= 4096:
        return ""
    length, remainder = divmod(size.value, c.sizeof(c.c_wchar))
    if remainder:
        return ""
    value = c.create_unicode_buffer(length)
    if message(c.c_void_p(index), 0x0811, value, c.sizeof(value)):
        return ""
    return value.value.casefold()


def _voice_endpoint(direction, configured, default):
    import winreg

    winmm = c.windll.winmm
    flow = "Render" if direction == "Out" else "Capture"
    prefix = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio"
    matches = []
    for index in range(getattr(winmm, f"wave{direction}GetNumDevs")()):
        endpoint = _wave_endpoint(winmm, direction, index)
        guid = re.search(r"\{[0-9a-f-]{36}\}$", endpoint)
        if guid is None:
            continue
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{prefix}\{flow}\{guid[0]}\Properties") as key:
                driver = winreg.QueryValueEx(key, "{b3f8fa53-0004-438e-9003-51a46e139bfc},6")[0]
                label = winreg.QueryValueEx(key, "{a45c254e-df1c-4efd-8020-67d146a850e0},2")[0]
                try:
                    friendly = winreg.QueryValueEx(key, "{a45c254e-df1c-4efd-8020-67d146a850e0},14")[0]
                except FileNotFoundError:
                    friendly = f"{label} ({driver})"
        except OSError:
            continue
        driver, label, friendly = (str(value).strip().casefold() for value in (driver, label, friendly))
        vb_cable = driver.startswith("vb-audio") and "cable" in driver
        if configured:
            virtual = vb_cable or driver in {"steam streaming microphone", "sonic studio virtual mixer"}
            matched = virtual and configured.strip().casefold() in {label, friendly}
        else:
            matched = vb_cable and label == default.casefold()
        if matched:
            matches.append(VoiceDevice(index, endpoint, driver=driver))
    return matches[0] if len(matches) == 1 else None


def persisted_capture_endpoints(pids):
    """Query the Win11 per-application capture policy. Empty IDs mean no override."""
    combase = c.windll.combase
    combase.WindowsGetStringRawBuffer.restype = c.c_wchar_p
    cls = "Windows.Media.Internal.AudioPolicyConfig"
    iid = (c.c_ubyte * 16).from_buffer_copy(UUID("ab3d4648-e242-459f-b02f-541c70306324").bytes_le)
    hstring, factory = c.c_void_p(), c.c_void_p()
    initialized = combase.RoInitialize(1)
    if initialized < 0 and initialized & 0xffffffff != 0x80010106:
        raise OSError("audio policy initialization failed")
    with ExitStack() as cleanup:
        if initialized >= 0:
            cleanup.callback(combase.RoUninitialize)
        if combase.WindowsCreateString(c.c_wchar_p(cls), len(cls), c.byref(hstring)) < 0:
            raise OSError("audio policy unavailable")
        cleanup.callback(combase.WindowsDeleteString, hstring)
        if combase.RoGetActivationFactory(hstring, c.byref(iid), c.byref(factory)) < 0 or not factory:
            raise OSError("audio policy unavailable")
        table = c.cast(factory, c.POINTER(c.POINTER(c.c_void_p))).contents
        cleanup.callback(c.WINFUNCTYPE(w.ULONG, c.c_void_p)(table[2]), factory)
        # IInspectable (6 slots), 19 policy methods, setter (25), getter (26).
        get = c.WINFUNCTYPE(c.c_long, c.c_void_p, w.DWORD, c.c_int, c.c_int,
                            c.POINTER(c.c_void_p))(table[26])
        endpoints = {}
        for pid in pids:
            roles = []
            for role in range(3):
                value = c.c_void_p()
                try:
                    result = get(factory, pid, 1, role, c.byref(value))
                    if result & 0xffffffff in {0x80070057, 0x80070490}:
                        roles.append("")
                        continue
                    if result < 0:
                        raise OSError(f"audio policy query failed ({result & 0xffffffff:#010x})")
                    path = combase.WindowsGetStringRawBuffer(value, None) if value else ""
                    match = re.search(r"\{0\.0\.1\.00000000\}\.\{[0-9a-f-]{36}\}", path or "", re.I)
                    roles.append(match[0].casefold() if match else "")
                finally:
                    if value:
                        combase.WindowsDeleteString(value)
            endpoints[pid] = tuple(roles)
        return endpoints


def voice_device(pids, config):
    try:
        out = _voice_endpoint("Out", config.get("voice_output_device", ""), "CABLE Input")
        mic = _voice_endpoint("In", config.get("voice_input_device", ""), "CABLE Output")
        if out is None or mic is None or out.driver != mic.driver:
            return None, "virtual_mic_unavailable"
        if not pids or not any(all(role == mic.endpoint for role in roles)
                               for roles in persisted_capture_endpoints(pids).values()):
            return None, "virtual_mic_unbound"
        return out._replace(capture_endpoint=mic.endpoint), "idle"
    except (AttributeError, OSError, TypeError, ValueError):
        return None, "virtual_mic_unavailable"


_virtual_mic_cache = {}
_virtual_mic_lock = Lock()


def virtual_mic_status(weixin_pids, config, *, force_refresh=False):
    pids = tuple(sorted(weixin_pids))
    hints = tuple(config.get(name) or "" for name in ("voice_output_device", "voice_input_device"))
    if not all(isinstance(hint, str) for hint in hints):
        return False, "virtual_mic_unavailable"
    key = hints, pids
    with _virtual_mic_lock:
        now = monotonic()
        entry = _virtual_mic_cache.get(key)
        if not force_refresh and entry is not None and now - entry[0] < 10.0:
            return entry[1]
        for expired in [item for item, value in _virtual_mic_cache.items() if now - value[0] >= 10.0]:
            del _virtual_mic_cache[expired]
        device, reason = voice_device(pids, config)
        result = device is not None, reason
        _virtual_mic_cache[key] = monotonic(), result
        return result


class _WaveFormat(c.Structure):
    _pack_ = 1
    _fields_ = [("tag", w.WORD), ("channels", w.WORD), ("rate", w.DWORD), ("byte_rate", w.DWORD),
                ("alignment", w.WORD), ("bits", w.WORD), ("extra", w.WORD)]


class _WaveHeader(c.Structure):
    _fields_ = [("data", c.c_void_p), ("size", w.DWORD), ("recorded", w.DWORD), ("user", c.c_size_t),
                ("flags", w.DWORD), ("loops", w.DWORD), ("next", c.c_void_p), ("reserved", c.c_size_t)]


_WAVERR_STILLPLAYING = 33
_MMSYSERR_INVALHANDLE = 5
_MMSYSERR_NODRIVER = 6
_wave_residuals = []
_wave_playback_lock = Lock()


def _cleanup_wave_output(winmm, handle, buffers, retries):
    # A failed unprepare leaves ownership with the driver until close succeeds.
    reset = winmm.waveOutReset(handle)
    if reset == _MMSYSERR_INVALHANDLE:
        _wave_residuals.clear()
        return
    if reset:
        logging.warning("waveOutReset failed (MMRESULT=%s)", reset)
    size = c.sizeof(_WaveHeader)
    playing = False
    for pair in buffers.copy():
        header = pair[1]
        result = winmm.waveOutUnprepareHeader(handle, c.byref(header), size)
        while result == _WAVERR_STILLPLAYING and retries:
            retries -= 1
            sleep(0.005)
            result = winmm.waveOutUnprepareHeader(handle, c.byref(header), size)
        if result == _MMSYSERR_INVALHANDLE:
            _wave_residuals.clear()
            return
        if result:
            logging.warning("waveOutUnprepareHeader failed (MMRESULT=%s)", result)
            playing |= result == _WAVERR_STILLPLAYING
        else:
            buffers.remove(pair)
    if playing:
        return
    close = winmm.waveOutClose(handle)
    if close and close != _MMSYSERR_INVALHANDLE:
        logging.warning("waveOutClose failed (MMRESULT=%s)", close)
    if close in (0, _MMSYSERR_INVALHANDLE, _MMSYSERR_NODRIVER):
        _wave_residuals.clear()


def play_voice_pcm(device, pcm, active):
    """Keep up to three 100 ms blocks queued and reset on interruption."""
    if not active():
        return False
    if not _wave_playback_lock.acquire(blocking=False):
        raise OSError("virtual output in use")
    try:
        return _play_voice_pcm(device, pcm, active)
    finally:
        _wave_playback_lock.release()


def _play_voice_pcm(device, pcm, active):
    winmm = c.windll.winmm
    if _wave_residuals:
        _cleanup_wave_output(winmm, *_wave_residuals[0], 0)
        if _wave_residuals:
            raise OSError("virtual output cleanup pending")
    if not pcm:
        return active()
    fmt = _WaveFormat(1, device.channels, device.rate, device.rate * device.channels * 2,
                      device.channels * 2, 16, 0)
    handle = c.c_void_p()
    if not active():
        return False
    if _wave_endpoint(winmm, "Out", device.index) != device.endpoint:
        raise OSError("virtual output changed")
    if winmm.waveOutOpen(c.byref(handle), device.index, c.byref(fmt), None, None, 0):
        raise OSError("cannot open virtual wave output")
    size = c.sizeof(_WaveHeader)
    step = fmt.alignment * (fmt.rate // 10)
    buffers = []
    _wave_residuals.append((handle, buffers))
    try:
        # Leave room for the driver to start and drain the virtual cable at the edges.
        padding = bytes(step)
        view = memoryview(pcm)
        chunks = (view[pos:pos + step] for pos in range(0, len(view), step))
        for chunk in chain((padding,), chunks, (padding,)):
            if len(buffers) == 3:
                _, header = buffers[0]
                deadline = monotonic() + 1.0
                while not header.flags & 1:  # WHDR_DONE
                    if not active():
                        return False
                    if monotonic() >= deadline:
                        raise OSError("virtual output stalled")
                    sleep(0.01)
                if winmm.waveOutUnprepareHeader(handle, c.byref(header), size):
                    raise OSError("cannot release virtual audio block")
                buffers.pop(0)
            if not active():
                return False
            block = (c.c_char * len(chunk)).from_buffer_copy(chunk)
            header = _WaveHeader(c.addressof(block), len(chunk))
            if winmm.waveOutPrepareHeader(handle, c.byref(header), size):
                raise OSError("cannot prepare virtual audio block")
            buffers.append((block, header))
            if not active():
                return False
            if winmm.waveOutWrite(handle, c.byref(header), size):
                raise OSError("cannot queue virtual audio block")
        deadline = monotonic() + 1.0
        while any(not header.flags & 1 for _, header in buffers):
            if not active():
                return False
            if monotonic() >= deadline:
                raise OSError("virtual output stalled")
            sleep(0.01)
        return active()
    finally:
        _cleanup_wave_output(winmm, handle, buffers, 10)


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(wav_bytes(sys.stdin.buffer.read(MAX_SILK + 1)))
    except Exception:
        sys.exit(1)
