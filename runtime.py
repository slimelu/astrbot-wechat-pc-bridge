import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("WECHAT_BRIDGE_DATA_DIR") or ROOT / "data").resolve()
LOGS = DATA / "logs"
MEDIA_PYTHON = None
PRIVATE = DATA
TMP = DATA / "tmp"
sys.dont_write_bytecode = True


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


class WindowsDPAPI:
    def unprotect(self, data):
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32")
        pointer = ctypes.POINTER(_Blob)
        unprotect = crypt.CryptUnprotectData
        unprotect.argtypes = [pointer, ctypes.POINTER(wintypes.LPWSTR), pointer,
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pointer]
        unprotect.restype = wintypes.BOOL
        free = kernel.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        source, output = _Blob(len(data), buffer), _Blob()
        try:
            if not unprotect(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
                raise ctypes.WinError(ctypes.get_last_error())
            return ctypes.string_at(output.data, output.size)
        finally:
            ctypes.memset(buffer, 0, len(data))
            if output.data:
                ctypes.memset(output.data, 0, output.size)
                free(output.data)


def protected(name):
    raw = (PRIVATE / "state" / name).read_bytes()
    return json.loads(WindowsDPAPI().unprotect(base64.b64decode(raw[7:]) if raw.startswith(b"dpapi1:") else raw))


def db_root(bot):
    databases = list((Path.home() / "Documents/xwechat_files").glob(f"{bot}_*/db_storage"))
    if len(databases) != 1:
        raise RuntimeError("机器人数据库目录无法唯一定位")
    return databases[0]


@contextmanager
def startup():
    global MEDIA_PYTHON
    TMP.mkdir(parents=True, exist_ok=True)
    os.environ.update(TEMP=str(TMP), TMP=str(TMP))
    with (DATA / "bridge.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SystemExit(0) from None
        ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)
        LOGS.mkdir(exist_ok=True)
        handler = RotatingFileHandler(LOGS / "bridge.log", maxBytes=5 * 1024 * 1024, backupCount=3,
                                      encoding="utf-8", delay=True)
        logging.basicConfig(handlers=[handler], level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s", force=True)
        logging.info("WeChatBridge 已启动")
        try:
            config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            try:
                local = json.loads((ROOT / "config.local.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                local = {}
            for field in ("bot_nickname", "id_map_start_id"):
                if field in local:
                    config.setdefault(field, local[field])
            MEDIA_PYTHON = config.get("media_python")
            yield config
        except Exception as exc:
            logging.error("WeChatBridge 已退出 (%s)", type(exc).__name__)
            raise SystemExit(1) from None
