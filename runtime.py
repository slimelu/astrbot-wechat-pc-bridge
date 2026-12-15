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
import re
import sys

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("WECHAT_BRIDGE_DATA_DIR") or ROOT / "data").resolve()
LOGS = DATA / "logs"
MEDIA_PYTHON = None
# Dependency paths must be available before importing the desktop and database modules.
try:
    with (ROOT / "config.json").open(encoding="utf-8-sig") as _file:
        _settings = json.load(_file)
except FileNotFoundError:
    _settings = {}
STATE = (ROOT / (os.environ.get("WECHAT_BRIDGE_STATE_DIR") or _settings.get("state_dir")
                 or DATA / "state")).resolve()
_deps = _settings.get("dependency_dirs")
if _deps is None:
    _deps = [DATA / "deps", DATA / "ui-runtime/deps"]
elif not isinstance(_deps, list) or any(not isinstance(p, str) or not p.strip() for p in _deps):
    raise ValueError("dependency_dirs 应为目录名称列表")
sys.path[:0] = [str((ROOT / p).resolve()) for p in _deps if (ROOT / p).is_dir()]
del _settings, _deps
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
    raw = (STATE / name).read_bytes()
    return json.loads(WindowsDPAPI().unprotect(base64.b64decode(raw[7:]) if raw.startswith(b"dpapi1:") else raw))


def account_folders(extra=None):
    roots = [Path.home() / "Documents/xwechat_files", Path.home() / "xwechat_files"]
    if extra:
        roots.insert(0, Path(extra))
    found = {}
    for parent in dict.fromkeys(roots):
        for folder in parent.glob("wxid_*"):
            if (folder / "db_storage").is_dir():
                found[folder.resolve()] = None
    return list(found)


def folder_account(name):
    return re.sub(r"_[a-fA-F0-9]{4}$", "", name)


def db_root(bot, config=None):
    if not isinstance(bot, str) or not re.fullmatch(r"[\w.-]{1,128}", bot):
        raise RuntimeError("机器人账号无效")
    config = config or {}
    folders = account_folders(config.get("xwechat_files_dir"))
    selected = config.get("account_folder")
    if selected and config.get("xwechat_files_dir"):
        parent = Path(config["xwechat_files_dir"]).resolve()
        folders = [folder for folder in folders if folder.parent == parent]
    matches = [folder / "db_storage" for folder in folders
               if (not selected or folder.name == selected)
               and folder_account(folder.name) == bot]
    if len(matches) != 1:
        raise RuntimeError("机器人数据库目录无法唯一定位")
    return matches[0]


def error_detail(exc):
    from traceback import TracebackException
    from wx_history import clean
    detail = TracebackException.from_exception(exc, max_group_width=sys.maxsize, max_group_depth=sys.maxsize,
                                               lookup_lines=False)
    # Keep nested exception causes without copying source lines or local file names.
    def reasons(error):
        if error.__cause__:
            yield from reasons(error.__cause__)
        elif error.__context__ and not error.__suppress_context__:
            yield from reasons(error.__context__)
        yield from error.format_exception_only()
        for child in error.exceptions or ():
            yield from reasons(child)

    text = clean(" ".join(reasons(detail)))
    return re.sub(r"(?i)(?:https?|file)://\S+|[\w.-]+@openim|[a-z0-9_-]{32,}|\b\d{5,}\b", "[已隐藏]", text)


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
            from dashboard_config import load
            config, _ = load(ROOT / "config.json")
            try:
                local = json.loads((ROOT / "config.local.json").read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                local = {}
            for field in ("bot_nickname", "id_map_start_id"):
                if field in local:
                    config.setdefault(field, local[field])
            MEDIA_PYTHON = config.get("media_python")
            yield config
        except Exception as exc:
            logging.error("WeChatBridge 已退出 (%s)", error_detail(exc))
            raise SystemExit(1) from None
