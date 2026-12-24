import asyncio
from functools import partial
import ctypes as c
from ctypes import wintypes as w
import logging
import os
import random
import re
import threading
import time

import runtime  # Set dependency paths before importing UI Automation.
import uiautomation as auto
from comtypes import COMError
from onebot_text import sanitize_outbound as sanitize_outbound
from wx_windows import dpi_context, window_matches


_TEXT_REOPEN_IDLE = 3.0
_CHAT_WINDOW_CLASS = re.compile(r"Qt\d+QWindowIcon")


class RestartProcess(c.Structure):
    _fields_ = [("pid", w.DWORD), ("started", w.FILETIME), ("name", w.WCHAR * 256),
                ("service", w.WCHAR * 64), ("type", w.DWORD), ("status", w.ULONG),
                ("session", w.DWORD), ("restartable", w.BOOL)]


class _ProcessEntry(c.Structure):
    _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                ("th32DefaultHeapID", c.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD),
                ("szExeFile", w.WCHAR * 260)]


kernel32 = c.WinDLL("kernel32", use_last_error=True)
kernel32.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = w.HANDLE
for process_api in (kernel32.Process32FirstW, kernel32.Process32NextW):
    process_api.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
    process_api.restype = w.BOOL
kernel32.CloseHandle.argtypes = [w.HANDLE]
kernel32.CloseHandle.restype = w.BOOL


class _GuiThreadInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("active", w.HWND), ("focus", w.HWND),
                ("capture", w.HWND), ("menu_owner", w.HWND), ("move_size", w.HWND),
                ("caret", w.HWND), ("caret_rect", w.RECT)]


user32 = c.WinDLL("user32", use_last_error=True)
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = w.HWND
user32.IsIconic.argtypes = user32.IsWindowVisible.argtypes = [w.HWND]
user32.IsIconic.restype = user32.IsWindowVisible.restype = w.BOOL
user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
user32.GetWindowThreadProcessId.restype = w.DWORD
user32.GetGUIThreadInfo.argtypes = [w.DWORD, c.POINTER(_GuiThreadInfo)]
user32.GetGUIThreadInfo.restype = w.BOOL
user32.GetAsyncKeyState.argtypes = [c.c_int]
user32.GetAsyncKeyState.restype = w.SHORT
user32.SetThreadDpiAwarenessContext.argtypes = [c.c_void_p]
user32.SetThreadDpiAwarenessContext.restype = c.c_void_p
user32.GetClientRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
user32.GetClientRect.restype = w.BOOL
user32.GetDpiForWindow.argtypes = [w.HWND]
user32.GetDpiForWindow.restype = w.UINT
user32.PostMessageW.argtypes = [w.HWND, w.UINT, c.c_size_t, c.c_ssize_t]
user32.PostMessageW.restype = w.BOOL
user32.GetWindow.argtypes = [w.HWND, w.UINT]
user32.GetWindow.restype = w.HWND
user32.SetWindowPos.argtypes = [w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT]
user32.SetWindowPos.restype = w.BOOL

MISSING = "请打开目标会话的独立窗口"
_FOCUSED_HWNDS: dict[int, tuple | int | None] = {}
_focus_lock = threading.Lock()
_focus_attempts: dict[int, dict[threading.Event, tuple[tuple | int | None, bool]]] = {}
_ACCOUNT_PIDS_TTL = 45.0
_account_pid_cache = {}
_account_pid_lock = threading.Lock()


class SendFailure(RuntimeError):
    """A fixed, user-facing send failure reason."""


class WindowMissing(SendFailure):
    def __init__(self, reason, *, unavailable=False):
        super().__init__(reason)
        self.unavailable = unavailable


class SendDeferred(SendFailure):
    def __init__(self, reason, code):
        super().__init__(reason)
        self.code = code


class RefocusBlocked(SendDeferred):
    """Raised only before the first focus click, never after typing."""
    window = None


_ENUM_WINDOW = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32.EnumWindows.argtypes = [_ENUM_WINDOW, w.LPARAM]
user32.ShowWindow.argtypes = [w.HWND, c.c_int]
user32.GetWindowTextLengthW.argtypes = [w.HWND]
user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
user32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
user32.GetForegroundWindow.restype = w.HWND
user32.SetForegroundWindow.argtypes = [w.HWND]


def _weixin_parents():
    handle = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        parents = {}
        row = _ProcessEntry(dwSize=c.sizeof(_ProcessEntry))
        ok = kernel32.Process32FirstW(handle, c.byref(row))
        while ok:
            if row.szExeFile.lower() == "weixin.exe":
                parents[row.th32ProcessID] = row.th32ParentProcessID
            ok = kernel32.Process32NextW(handle, c.byref(row))
        error = c.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise c.WinError(error)
        return parents
    finally:
        kernel32.CloseHandle(handle)


def _restart_manager_pids(files):
    if not files:
        return set()
    rm = c.WinDLL("rstrtmgr")
    session, key = w.DWORD(), c.create_unicode_buffer(33)
    if error := rm.RmStartSession(c.byref(session), 0, key):
        raise OSError(error, "RmStartSession")
    try:
        paths = (w.LPCWSTR * len(files))(*files)
        if error := rm.RmRegisterResources(session, len(files), paths, 0, None, 0, None):
            raise OSError(error, "RmRegisterResources")
        needed, count, reasons, rows = w.UINT(), w.UINT(), w.DWORD(), None
        for _ in range(4):
            error = rm.RmGetList(session, c.byref(needed), c.byref(count), rows, c.byref(reasons))
            if error != 234:  # ERROR_MORE_DATA, e.g. another holder appeared mid-scan
                break
            count.value = needed.value
            rows = (RestartProcess * count.value)()
        if error:
            raise OSError(error, "RmGetList")
        return {rows[i].pid for i in range(count.value)}
    finally:
        rm.RmEndSession(session)


def account_pids(root, *, full_scan=False, parents=None):
    with _account_pid_lock:
        if parents is None:
            parents = _weixin_parents()
        if not parents:
            _account_pid_cache.pop(root, None)
            return set(), {}
        tree = frozenset(parents.items())
        cached = _account_pid_cache.get(root)
        if not full_scan and cached and cached[0] == tree and time.monotonic() < cached[1]:
            holders, family = cached[2]
            return holders.copy(), family.copy()
        primary = root / "message" / "message_0.db"
        holders = (_restart_manager_pids([str(primary)]) & parents.keys()
                   if not full_scan and primary.is_file() else set())
        if not holders:
            files = [str(p) for p in root.rglob("*.db*") if p.name.endswith((".db", ".db-wal"))]
            holders = _restart_manager_pids(files) & parents.keys()
        family = _account_family(holders, parents)
        if root not in _account_pid_cache and len(_account_pid_cache) >= 32:
            _account_pid_cache.pop(next(iter(_account_pid_cache)))
        _account_pid_cache[root] = tree, time.monotonic() + _ACCOUNT_PIDS_TTL, (holders, family)
        return holders.copy(), family.copy()


def _invalidate_account_pids(root):
    with _account_pid_lock:
        return _account_pid_cache.pop(root, None) is not None


def _account_family(holders, parents):
    family = set(holders)
    while True:
        expanded = family | {parent for pid, parent in parents.items() if pid in family and parent in parents}
        expanded |= {pid for pid, parent in parents.items() if parent in expanded}
        if expanded == family:
            return {pid: parents[pid] for pid in family}
        family = expanded


def controls(root):
    try:
        pid = root.ProcessId
        edits, buttons = [], []
        for node, _ in auto.WalkControl(root):
            if node.ProcessId != pid:
                continue
            kind = node.ControlTypeName
            if kind == "EditControl" and node.AutomationId == "chat_input_field":
                edits.append(node)
            elif kind == "ButtonControl" and node.Name == "发送":
                buttons.append(node)
    except COMError as exc:
        raise WindowMissing(MISSING) from exc
    return edits, buttons


def _gui_thread_info(hwnd):
    pid = w.DWORD()
    tid = user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
    info = _GuiThreadInfo(size=c.sizeof(_GuiThreadInfo))
    if tid and user32.GetGUIThreadInfo(tid, c.byref(info)):
        return info
    return None


def _observe_foreground_locked():
    import wx_desktop

    fg = user32.GetForegroundWindow()
    attempts = _focus_attempts.get(fg)
    if fg in _FOCUSED_HWNDS or attempts:
        stamp = wx_desktop.human_input_stamp()
        if _FOCUSED_HWNDS.get(fg, stamp) != stamp:
            _FOCUSED_HWNDS.pop(fg, None)
        for touched, (started, refocusing) in (attempts or {}).items():
            # Cursor motion alone cannot take over a cached editor. During
            # refocus it can also mean the user is moving into the chat.
            if not refocusing and isinstance(stamp, tuple) and isinstance(started, tuple):
                changed = stamp[1] != started[1]
            else:
                changed = stamp != started
            if changed:
                touched.set()
    return fg


def observe_foreground():
    with _focus_lock:
        return _observe_foreground_locked()


def _idle_for_post(hwnd):
    if observe_foreground() != hwnd:
        return True
    import wx_desktop

    if wx_desktop._desktop_locked(confirmed=True):
        return wx_desktop._typing_or_click_idle(3.0, locked=True)
    if not wx_desktop._typing_or_click_idle(3.0):
        return False
    info = _gui_thread_info(hwnd)
    if info is None:
        raise SendFailure("无法读取目标窗口输入状态")
    if info.flags & 0x1C:
        return False
    return not any(user32.GetAsyncKeyState(k) & 0x8000 for k in (0x01, 0x02, 0x10, 0x11, 0x12, 0x5B, 0x5C))


def worker_stopped(active):
    return hasattr(active, "stopped") and active.stopped()


def send_anchor(active):
    from wx_desktop import _sent_state
    reader, chat = active.target
    baseline = _sent_state(reader, chat, reader.config["bot_wxid"], kind="text")
    if not any(baseline.values()):
        raise SendFailure("没有可用于确认发送结果的消息分片")
    return active.target, baseline


class MediaUnconfirmed(SendFailure):
    def __init__(self, elapsed_ms=0, last_error=None):
        super().__init__("wx_media_unconfirmed")
        self.elapsed_ms = elapsed_ms
        self.last_error = last_error


def confirm_sent(target, kind, since_ts, *, report=None, expected_md5=None):
    """since_ts is the pre-submit per-shard watermark, including same-second rows."""
    import sqlite3
    from wx_desktop import _sent_state
    reader, chat = target
    started = time.monotonic()
    last_error = None
    deadline = started + (2.0 if kind == "text" else 5.0)
    checked = {}
    while time.monotonic() < deadline:
        try:
            if _sent_state(reader, chat, reader.config["bot_wxid"], since_ts, checked, kind=kind,
                           expected_md5=expected_md5):
                return True
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            if isinstance(exc, ValueError) and str(exc) in ("message database shards changed", "message database shard replaced"):
                last_error = "shards_changed"
                break
            last_error = type(exc).__name__
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    elapsed = round((time.monotonic() - started) * 1000)
    if report is not None:
        report.update(elapsed_ms=elapsed, last_error=last_error)
    logging.warning("微信%s已提交，目标会话未确认落库，不重试 elapsed_ms=%d last_error=%s", kind, elapsed, last_error)
    return False


def _post_click(hwnd, x, y):
    lp = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    for msg, wp in ((0x0200, 0), (0x0201, 1), (0x0202, 0)):
        if not user32.PostMessageW(hwnd, msg, wp, lp):
            raise SendFailure("PostMessageW 点击失败")


def _fullscreen_busy(target=None, *, report_lock=False):
    import wx_desktop

    try:
        reason = wx_desktop._notification_blocked() or wx_desktop._foreground_blocked(target)
        if reason == "screen_locked":  # Ordinary background text uses the confirmed idle tick.
            return reason if report_lock else False
        if reason == "fullscreen_d3d":
            return "fullscreen_window"
        if reason in ("presentation_mode", "dnd"):
            return "dnd"
        return reason or False
    except OSError as exc:
        return wx_desktop._foreground_error("api_error", 0, getattr(exc, "winerror", None) or type(exc).__name__)


def refocus_status(window):
    import wx_desktop

    hwnd, pid, title = window
    try:
        if (not window_matches(user32, hwnd, pid, title) or user32.IsIconic(hwnd)
                or not user32.IsWindowVisible(hwnd)):
            return "window_missing"
        fg = user32.GetForegroundWindow()
        if not fg:
            return "screen_locked" if wx_desktop._desktop_locked(confirmed=True) else "foreground_check_error"
        if fg == hwnd and (not _idle_for_post(hwnd) or not wx_desktop._keyboard_idle(3.0)):
            return "input_busy"
        return _fullscreen_busy(hwnd, report_lock=True)
    except WindowMissing:
        return "window_missing"
    except (SendFailure, OSError):
        return "foreground_check_error"


def _window_above(hwnd, ref_hwnd):
    for _ in range(64):
        ref_hwnd = user32.GetWindow(ref_hwnd, 3)  # GW_HWNDPREV
        if not ref_hwnd:
            return False
        if ref_hwnd == hwnd:
            return True
    return False


def _sink_below_foreground(hwnd, fg, *, asynchronous=False):
    if _window_above(hwnd, fg):
        # HWND_BOTTOM with SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOSENDCHANGING.
        flags = 0x0413
        if asynchronous:
            flags |= 0x4000  # SWP_ASYNCWINDOWPOS
        user32.SetWindowPos(hwnd, w.HWND(1), 0, 0, 0, 0, flags)


def send_postmessage(root, hwnd, text, active, *, target_valid=lambda: True, target_ready=lambda: True):
    import wx_desktop

    touched = threading.Event()
    with _focus_lock:
        _observe_foreground_locked()
        need_click = hwnd not in _FOCUSED_HWNDS
        _FOCUSED_HWNDS.pop(hwnd, None)
        _focus_attempts.setdefault(hwnd, {})[touched] = wx_desktop.human_input_stamp(), need_click
    try:
        return _send_postmessage(root, hwnd, text, active, target_valid, target_ready, need_click, touched)
    finally:
        with _focus_lock:
            attempts = _focus_attempts[hwnd]
            del attempts[touched]
            if not attempts:
                del _focus_attempts[hwnd]


def _send_postmessage(root, hwnd, text, active, target_valid, target_ready, need_click, touched):
    import wx_desktop

    wait_until = time.monotonic() + (8.0 if need_click else 3.2)

    def defer_input(reason):
        logging.info("%s hwnd=%s fg=%s need_click=%s",
                     reason, hwnd, user32.GetForegroundWindow(), need_click)
        monitor = wx_desktop._INPUT_MONITOR
        if monitor is None or not monitor.thread.is_alive():
            raise SendFailure("微信输入监测不可用")
        raise SendDeferred(reason, "input_busy")

    def wait_for_input(*, late=False):
        waited = False
        while True:
            idle = _idle_for_post(hwnd)
            if late and (waited or not idle) and not wx_desktop._typing_or_click_idle(3.0):
                defer_input("目标窗口近期有键鼠输入，已跳过后台发送")
            if idle:
                return waited
            if not active() or not target_valid():
                return None
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                defer_input("键鼠正忙或菜单打开，暂缓后台发送")
            time.sleep(min(0.05, remaining))
            waited = True

    def defer_refocus(reason):
        logging.info("后台输入框重聚已暂缓 (%s) hwnd=%s fg=%s",
                     reason, hwnd, user32.GetForegroundWindow())
        raise SendDeferred(reason, "input_busy")

    def can_refocus() -> int | None:
        deadline = min(wait_until, getattr(active, "deadline", None) or wait_until)
        for attempt in range(3):
            if attempt:
                if not active() or not target_valid():
                    return None
                if time.monotonic() + 0.12 >= deadline:
                    raise SendDeferred("无法确认前台窗口状态", "foreground_check_error")
                time.sleep(0.12)
                if not active() or not target_valid():
                    return None
                if time.monotonic() >= deadline:
                    raise SendDeferred("无法确认前台窗口状态", "foreground_check_error")
            fg = observe_foreground()
            busy = fg and _fullscreen_busy(hwnd)
            locked = wx_desktop._desktop_locked(confirmed=True)
            idle = (wx_desktop._typing_or_click_idle(3.0, locked=True) if locked
                    else wx_desktop._typing_or_click_idle(3.0))
            if observe_foreground() != fg:
                return None
            if busy in ("fullscreen_window", "dnd"):
                raise RefocusBlocked("全屏或免打扰中，暂缓后台输入框重聚", busy)
            if attempt and not fg and not locked:
                busy = wx_desktop._foreground_error("empty_hwnd", 0)
            if not busy:
                break
            if busy != "foreground_check_error" or attempt == 2:
                raise SendDeferred("无法确认前台窗口状态", "foreground_check_error")
        if locked:
            if getattr(active, "refocus", False):
                raise SendDeferred("已锁屏", "screen_locked")
            return (fg or 0) if idle else None  # Confirmed lock screen only.
        if not fg or not idle:
            return None
        if fg == hwnd and not wx_desktop._keyboard_idle(3.0):
            return None
        info = _gui_thread_info(fg)
        # GUI_INMOVESIZE and all three menu modes.
        if info is None or info.flags & 0x1E or info.capture:
            return None
        if any(user32.GetAsyncKeyState(key) & 0x8000
               for key in (1, 2, 4, 5, 6, 0x10, 0x11, 0x12, 0x5B, 0x5C)):
            return None
        return fg if observe_foreground() == fg else None

    if not need_click and wait_for_input() is None:
        return False
    with dpi_context(user32):
        rect = w.RECT()
        if not user32.GetClientRect(hwnd, c.byref(rect)):
            raise SendFailure("无法读取群窗口尺寸")
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 280 or height < 240:
            raise SendFailure("群窗口尺寸过小")
        scale = (user32.GetDpiForWindow(hwnd) or 96) / 96.0
    clean = "  ".join(line.strip() for line in text.replace("\r\n", "\n").splitlines() if line.strip())
    if not clean:
        return False
    if need_click:
        x = max(60, min(width - 60, width // 2 + random.randint(-20, 20)))
        y = max(40, min(height - 35, height - int((68 + random.randint(-5, 5)) * scale)))
    while True:
        if not need_click or can_refocus() is not None:
            if not target_ready():
                return False
            if not need_click:
                waited = wait_for_input(late=True)
                if waited is None:
                    return False
                if not waited:
                    break
                continue
            prev_fg = can_refocus()
            if prev_fg is not None and time.monotonic() <= wait_until:
                break
        if not active() or not target_valid():
            return False
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            defer_refocus("键鼠正在操作或窗口状态不允许后台输入框重聚")
        time.sleep(min(0.05, remaining))
    target, before = send_anchor(active)
    if not active() or not target_valid():
        return False
    if not need_click:
        waited = wait_for_input(late=True)
        if waited is None or waited and not target_ready():
            return False
    if need_click:
        if can_refocus() != prev_fg:
            defer_refocus("锚点读取期间前台或输入状态变化")
        with _focus_lock:
            click_stamp = wx_desktop.human_input_stamp()
            can_click = (_observe_foreground_locked() or 0) == prev_fg and not touched.is_set()
            if can_click:
                # Input elsewhere during the idle wait predates the actual refocus.
                _focus_attempts[hwnd][touched] = click_stamp, True
        if not can_click:
            defer_refocus("键鼠正忙或菜单打开，暂缓后台发送")
        if not active() or not target_valid() or worker_stopped(active):
            return False
        _post_click(hwnd, x, y)
        settle_until = time.monotonic() + 0.12
        while True:
            observe_foreground()
            if touched.is_set():
                break
            if prev_fg and prev_fg != hwnd:
                _sink_below_foreground(hwnd, prev_fg, asynchronous=True)
            remaining = settle_until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.005, remaining))
    fg = observe_foreground()
    if need_click and (not _idle_for_post(hwnd) or touched.is_set()):
        defer_refocus("键鼠正忙或菜单打开，暂缓后台发送")
    if not need_click and touched.is_set():
        defer_input("目标窗已进入前台，暂缓后台发送")
    sink_after_return = not need_click and bool(fg and fg != hwnd and not _window_above(hwnd, fg))
    if not _type_and_submit(hwnd, clean, active, target_valid, touched, need_click):
        return False

    if need_click:
        observe_foreground()
        if prev_fg and prev_fg != hwnd and not touched.is_set():
            _sink_below_foreground(hwnd, prev_fg, asynchronous=True)
    elif sink_after_return and observe_foreground() == fg and not touched.is_set():
        _sink_below_foreground(hwnd, fg)
    if not confirm_sent(target, "text", before):
        return False
    valid = target_valid()
    with _focus_lock:
        confirmed_fg = _observe_foreground_locked()
        if valid and not touched.is_set() and not worker_stopped(active):
            if len(_FOCUSED_HWNDS) >= 128:
                _FOCUSED_HWNDS.pop(next(iter(_FOCUSED_HWNDS)))
            _FOCUSED_HWNDS[hwnd] = _focus_attempts[hwnd][touched][0]
    if not worker_stopped(active) and need_click and valid and confirmed_fg == hwnd and prev_fg and prev_fg != hwnd and not touched.is_set():
        _sink_below_foreground(hwnd, prev_fg, asynchronous=True)
    return True


def _type_and_submit(hwnd, clean, active, target_valid, touched, need_click):
    """Only roll back before the first accepted Return and while the draft is still ours."""
    raw = clean.encode("utf-16-le")
    delay = min(0.020, 1.6 / len(clean))
    typing_deadline = time.monotonic() + 1.6
    typed = 0

    def input_still_safe():
        return not touched.is_set() and _idle_for_post(hwnd) and not touched.is_set()

    def rollback_typed():
        for _ in range(typed):
            if not target_valid() or not input_still_safe() or worker_stopped(active):
                return
            user32.PostMessageW(hwnd, 0x0100, 0x08, 0x000E0001)
            user32.PostMessageW(hwnd, 0x0101, 0x08, c.c_int32(0xC00E0001).value)

    for idx in range(0, len(raw), 2):
        unit = int.from_bytes(raw[idx:idx + 2], "little")
        if not target_valid() or (not 0xDC00 <= unit <= 0xDFFF and not active()):
            rollback_typed()
            logging.warning("后台输入期间发送窗口已过期，已停止输入")
            return False
        if not input_still_safe():
            raise SendDeferred(f"目标窗口正在使用，已停止后台输入 typed={typed}", "input_busy")
        if worker_stopped(active):
            return False
        if not user32.PostMessageW(hwnd, 0x0102, unit, 1):
            rollback_typed()
            raise SendFailure("WM_CHAR 投递失败")
        if not 0xDC00 <= unit <= 0xDFFF:
            typed += 1
        if idx + 2 < len(raw) and not 0xD800 <= unit <= 0xDBFF:
            pause = min(random.uniform(delay * 0.4, delay), typing_deadline - time.monotonic())
            if pause > 0:
                time.sleep(pause)
    time.sleep(random.uniform(0.18, 0.40))
    if not active() or not target_valid():
        rollback_typed()
        logging.warning("后台输入后发送窗口已过期，已跳过回车")
        return False
    if not input_still_safe():
        raise SendDeferred(f"目标窗口正在使用，已跳过后台回车 typed={typed}", "input_busy")
    submitting = getattr(active, "submitting", None)
    if submitting is not None and not submitting(lambda: not touched.is_set()):
        rollback_typed()
        return False
    if not user32.PostMessageW(hwnd, 0x0100, 0x0D, 0x001C0001):
        if submitted := getattr(active, "submitted", None):
            submitted.clear()
        rollback_typed()
        raise SendFailure("回车按下投递失败")
    if not target_valid() or not user32.PostMessageW(hwnd, 0x0101, 0x0D, c.c_int32(0xC01C0001).value):
        logging.warning("回车抬起投递返回异常")
    return True


def find_group_window(root, group, title, *, visible_only=False):
    """Keep the legacy keyword. Hidden or minimized targets are never safe for delivery."""
    try:
        return _find_group_window(root, group, title)
    except COMError as exc:
        raise WindowMissing(MISSING) from exc


def _find_group_window(root, group, title):
    holders, family = account_pids(root)
    if selected := _scan_group_window(holders, family, group, title):
        return selected
    if _invalidate_account_pids(root):
        holders, family = account_pids(root, full_scan=True)
        if selected := _scan_group_window(holders, family, group, title):
            return selected
    matches = _native_chat_windows(family, {title}, chat_class=True) if title else []
    if sum(visible for _, _, _, visible in matches) == 1:
        time.sleep(0.08)
        if selected := _scan_group_window(holders, family, group, title):
            return selected
    minimized = any(not visible and user32.IsIconic(hwnd) for hwnd, _, _, visible in matches)
    logging.info("微信目标独立窗不可用: minimized=%s matched=%d", minimized, len(matches))
    unavailable = bool(len(matches) == 1 and minimized and matches[0][1] in holders)
    if holders and title and not matches and not _native_chat_windows(family, {title}, strict=True):
        unavailable = not any(
            window.ProcessId in family and window.AutomationId == "ChatSingleWindow" + group
            for window in auto.GetRootControl().GetChildren()
        )
    raise WindowMissing(MISSING, unavailable=unavailable)


def _scan_group_window(holders, family, group, title):
    exact, titled = [], []
    for window in auto.GetRootControl().GetChildren():
        try:
            if window.ProcessId not in family or not (hwnd := window.NativeWindowHandle):
                continue
            aid = window.AutomationId
            if window.ProcessId in holders and aid == "ChatSingleWindow" + group:
                exact.append((hwnd, window))
            elif (title and not aid and _CHAT_WINDOW_CLASS.fullmatch(getattr(window, "ClassName", "") or "")
                  and window.Name == title):
                titled.append((hwnd, window))
        except COMError:
            continue
    selected = exact or titled
    if len(selected) != 1:
        return None
    hwnd, window = selected[0]
    if window.ProcessId not in holders:
        return None
    if not exact:
        matches = _native_chat_windows(family, {title})
        if len(matches) != 1 or matches[0][:2] != (hwnd, window.ProcessId):
            return None
    if exact and title and window.Name != title:
        return None
    if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd) or window.IsOffscreen:
        return None
    return hwnd, window, bool(exact)


def _native_chat_windows(family, titles, *, hidden_only=False, chat_class=False, strict=False):
    handles = []

    @_ENUM_WINDOW
    def collect(hwnd, _):
        pid = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
        if pid.value not in family:
            return True
        visible = not user32.IsIconic(hwnd) and bool(user32.IsWindowVisible(hwnd))
        if hidden_only and visible:
            return True
        name = c.create_unicode_buffer(user32.GetWindowTextLengthW(hwnd) + 1)
        user32.GetWindowTextW(hwnd, name, len(name))
        if name.value in titles:
            if chat_class:
                native_class = c.create_unicode_buffer(256)
                if (not user32.GetClassNameW(hwnd, native_class, len(native_class))
                        or not _CHAT_WINDOW_CLASS.fullmatch(native_class.value)):
                    return True
            handles.append((hwnd, pid.value, name.value, visible))
        return True

    if not user32.EnumWindows(collect, 0):
        if strict:
            raise SendFailure("无法枚举微信独立窗口")
        return []
    return handles


def status_windows(root, titles, *, include_pids=False, account=None):
    messages = root / "message"
    if not any(messages.glob("message_*.db")):
        return (False, {}, []) if include_pids else (False, {})
    holders, family = account_pids(root) if account is None else account
    matches = {}
    if holders and titles:
        for _, pid, title, visible in _native_chat_windows(family, titles, chat_class=True):
            matches.setdefault(title, []).append(visible if pid in holders else None)
    return (bool(holders), matches, sorted(holders)) if include_pids else (bool(holders), matches)


def _matching_restorable_windows(holders, family, chat, title):
    if not title:
        return []
    exact, fallback = [], []
    windows = _native_chat_windows(family, {title})
    for hwnd, pid, _, visible in windows:
        if visible or pid not in holders:
            continue
        try:
            window = auto.ControlFromHandle(hwnd)
            if window.ProcessId != pid or window.Name != title:
                continue
            if window.AutomationId == "ChatSingleWindow" + chat:
                exact.append((hwnd, pid))
            elif (len(windows) == 1 and not window.AutomationId
                  and _CHAT_WINDOW_CLASS.fullmatch(window.ClassName or "")):
                fallback.append((hwnd, pid))
        except (COMError, OSError):
            continue
    return exact or fallback


def reopen_chat(root, chat, title, min_idle_sec, active, *, idle_checked=False):
    # Historical probes confirm restoring an existing child. Creating a new one
    # requires a verified native/UIA action for the installed client build.
    import wx_desktop

    with auto.UIAutomationInitializerInThread():
        holders, family = account_pids(root)
        matches = _matching_restorable_windows(holders, family, chat, title)
        if len(matches) != 1:
            return False
        hwnd, pid = matches[0]
        original = user32.GetForegroundWindow()
        hidden, iconic = not user32.IsWindowVisible(hwnd), user32.IsIconic(hwnd)
        if not original or not active():
            return False
        if idle_checked:
            if not wx_desktop._keyboard_idle(min_idle_sec) or _fullscreen_busy(hwnd):
                return False
        elif not wx_desktop.pc_is_truly_idle(min_idle_sec)[0]:
            return False
        if (not active()
                or _matching_restorable_windows(holders, family, chat, title) != [(hwnd, pid)]
                or original != user32.GetForegroundWindow() or not active()
                or not window_matches(user32, hwnd, pid, title)):
            return False
        succeeded = False
        user_took_over = False
        try:
            user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
            for _ in range(10):
                user_took_over = (user32.GetForegroundWindow() not in (original, hwnd)
                                  or not wx_desktop._keyboard_idle(min_idle_sec))
                if user_took_over or not active():
                    break
                selected = _scan_group_window(holders, family, chat, title)
                if selected and check_restored(selected, (hwnd, pid), title):
                    succeeded = True
                    break
                time.sleep(0.05)
        finally:
            try:
                if not worker_stopped(active) and original != hwnd and user32.GetForegroundWindow() == hwnd:
                    if not wx_desktop._keyboard_idle(min_idle_sec):
                        user_took_over = True
                        succeeded = False
                    elif (wx_desktop.restorable_foreground(user32, original)
                          and (not user32.SetForegroundWindow(original)
                          or user32.GetForegroundWindow() != original)):
                        logging.debug("微信窗口恢复后无法还原前台")
            finally:
                if not succeeded and not user_took_over and window_matches(user32, hwnd, pid, title) and not worker_stopped(active):
                    if hidden:
                        user32.ShowWindow(hwnd, 0)
                    elif iconic:
                        user32.ShowWindow(hwnd, 7)
        return (hwnd, pid) if succeeded else None


def check_restored(selected, restored, title):
    hwnd, window, exact = selected
    return (bool(title) and (hwnd, window.ProcessId) == restored and window.Name == title
            and (exact or (not window.AutomationId
                           and _CHAT_WINDOW_CLASS.fullmatch(window.ClassName or "") is not None)))


def send_uia(root, group, title, text, active, *, restored=None, refocus=False):
    with auto.UIAutomationInitializerInThread():
        selected = find_group_window(root, group, title)
        if restored is not None and not check_restored(selected, restored, title):
            _invalidate_account_pids(root)
            if refocus:
                raise SendDeferred("目标窗口已变更", "window_missing")
            return False
        hwnd, window, exact = selected
        pid = window.ProcessId

        def target_ready():
            current = find_group_window(root, group, title)
            if current[2] == exact and check_restored(current, (hwnd, pid), title):
                return True
            _invalidate_account_pids(root)
            return False

        def target_valid():
            if (window_matches(user32, hwnd, pid, title)
                    and (not refocus or user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd))):
                return True
            _invalidate_account_pids(root)
            return False

        if "\n" in text and not refocus:
            import wx_desktop
            try:
                result = wx_desktop.try_multiline(hwnd, window, exact, text, active, target_valid)
            except WindowMissing:
                return False  # Never reopen and replay an interrupted paste.
            if result is not None or active.submitted.is_set() or not active():
                return bool(result)
        try:
            return send_postmessage(root, hwnd, text, active,
                                    target_valid=target_valid, target_ready=target_ready)
        except RefocusBlocked as exc:
            exc.window = hwnd, pid, title
            raise


class Sender:
    def __init__(self, root, interval, worker=send_uia, *, media_idle_sec=120.0):
        self.root, self.interval, self.worker = root, interval, worker
        self.lock, self.last, self.pending = asyncio.Lock(), {}, None
        self.reader = None
        self.pending_until = 0
        self.timeout = 15.0
        self.media_idle_sec, self.reopen_after = media_idle_sec, {}
        self.last_error, self.consecutive_send_failures = "", 0
        self.last_deferral = None

    def record_send_result(self, sent, reason="微信发送未完成"):
        self.last_error = "" if sent else reason
        self.consecutive_send_failures = 0 if sent else self.consecutive_send_failures + 1
        if not sent:
            extra = {"wechat_send_failure_reason": reason}
            logging.warning("微信发送失败 (%s)", reason, extra=extra)
            if self.consecutive_send_failures >= 3:
                logging.error("微信连续发送失败 (%d次): %s", self.consecutive_send_failures, reason, extra=extra)
        return sent

    async def pace(self, group, until=float("inf")):
        if self.interval > 0 and group in self.last:
            interval = self.interval + random.uniform(0.0, min(1.8, self.interval * 0.6))
            earliest = self.last[group] + interval
            if earliest >= until:
                return False
            delay = earliest - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        return time.monotonic() < until

    async def send(self, group, title, text, until, *, sanitized=False, guard=None):
        async with self.lock:
            return await self.send_locked(group, title, text, until, sanitized=sanitized, guard=guard)

    async def send_locked(self, group, title, text, until, *, sanitized=False, guard=None,
                          allow_wait=False, resume=None, wait_until=None):
        self.last_deferral = None
        if not sanitized:
            text = sanitize_outbound(text)
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip().replace("\n", "\r\n")
        already_paced = resume is not None and allow_wait
        if not text or (not already_paced and not await self.pace(group, until)) or guard and not guard():
            if wait_until is not None and time.monotonic() >= wait_until:
                self.last_error, self.last_deferral = "全屏等待到期", "fullscreen_wait_expired"
                return False
            self.last_error = "消息为空、已过期或授权已变更"
            return False
        if self.worker_busy():
            return self.record_send_result(False, "上次微信调用仍在返回")
        waiting = False
        try:
            if callable(title):
                resolve_title, access_guard = title, guard
                title = resolve_title()
                guard = lambda: (access_guard is None or access_guard()) and resolve_title() == title
            worker = self.send_with_recovery
            if resume:
                # Never reopen, switch windows or fall back to a clipboard paste on wake.
                if title != resume[2]:
                    raise SendDeferred("目标窗口已变更", "window_missing")
                def worker(root, chat, title, body, active):
                    active.target = self.reader, chat
                    active.refocus = True
                    if not allow_wait and (status := refocus_status(resume)):
                        raise SendDeferred("分段重聚条件失效", status)
                    try:
                        return self.worker(root, chat, title, body, active, restored=resume[:2], refocus=True)
                    except WindowMissing as exc:
                        raise SendDeferred("目标窗口已关闭", "window_missing") from exc
            sent = await self.run_worker(worker, until, self.root, group, title, text,
                                         guard=guard, wait_until=wait_until)
            return self.record_send_result(sent)
        except SendDeferred as exc:
            if allow_wait and isinstance(exc, RefocusBlocked) and exc.window is not None:
                waiting = True
                raise
            self.last_error = str(exc)
            self.last_deferral = exc.code
            logging.info("微信发送避让 (%s)", exc.code)
            return False
        except SendFailure as exc:
            return self.record_send_result(False, str(exc))
        except TimeoutError:
            return self.record_send_result(False, "微信发送超时")
        except Exception as exc:
            return self.record_send_result(False, f"微信发送异常 ({type(exc).__name__})")
        finally:
            if not waiting:
                self.last[group] = time.monotonic()

    def ensure_window(self, root, chat, title, active, *, text_send=False):
        import wx_desktop

        if not title or time.monotonic() < self.reopen_after.get(chat, 0) or not active():
            return False
        threshold = _TEXT_REOPEN_IDLE if text_send else self.media_idle_sec
        if text_send:
            idle = wx_desktop._keyboard_idle(threshold) and not _fullscreen_busy()
            reason = "input_or_fullscreen"
        else:
            idle, reason = wx_desktop.pc_is_truly_idle(threshold)
        if not idle:
            logging.info("微信独立窗缺失，空闲门禁已跳过 (%s)", reason)
            return False
        try:
            if restored := reopen_chat(root, chat, title, threshold, active, idle_checked=True):
                return restored
        except (COMError, OSError, RuntimeError) as exc:
            logging.warning("微信独立窗恢复失败 (%s)", type(exc).__name__)
            if text_send:
                raise SendFailure(f"微信独立窗恢复失败 ({type(exc).__name__})") from exc
        self.reopen_after[chat] = time.monotonic() + 10
        logging.warning("微信独立窗无法恢复，请手动打开目标会话")
        return False

    def with_target_window(self, chat, title, active, operation, *, text=False):
        """Only a missing window before submission permits one restored lookup."""
        import wx_desktop

        active.media_idle_sec = self.media_idle_sec
        active.target = self.reader, chat
        try:
            return operation(active)
        except WindowMissing as exc:
            if active.submitted.is_set():
                raise
            restored = self.ensure_window(self.root, chat, title, active, text_send=text)
            if not restored or not active():
                if text and exc.unavailable and active():
                    raise SendDeferred(str(exc), "window_missing") from exc
                raise

        def ready():
            return active() and (not text or wx_desktop._keyboard_idle(_TEXT_REOPEN_IDLE))

        ready.deadline = getattr(active, "deadline", None)
        ready.media_idle_sec = active.media_idle_sec
        ready.target, ready.stopped = active.target, active.stopped
        ready.submitting, ready.submitted = active.submitting, active.submitted
        return operation(ready, restored=restored)

    def send_with_recovery(self, root, chat, title, text, active):
        return self.with_target_window(chat, title, active, partial(self.worker, root, chat, title, text), text=True)

    def send_images_with_recovery(self, root, chat, title, paths, min_idle_sec, active):
        import wx_desktop
        try:
            return self.with_target_window(chat, title, active,
                partial(wx_desktop.send_images, root, chat, title, paths, min_idle_sec))
        except WindowMissing:
            return False, "window_missing"

    def media_ready(self, chat, title, active):
        import wx_desktop
        try:
            return self.with_target_window(chat, title, active, partial(wx_desktop.media_ready, self.root, chat, title))
        except WindowMissing:
            return False

    def send_voice_with_recovery(self, reader, chat, title, own, pcm, config, idle, latest, active):
        import wx_desktop
        try:
            return self.with_target_window(chat, title, active,
                partial(wx_desktop.send_voice, reader, chat, title, own, pcm, config, idle, latest))
        except WindowMissing as exc:
            raise wx_desktop.VoiceGateDeferred("window_missing") from exc

    def worker_busy(self):
        pending = self.pending
        if pending and not pending.done():
            if time.monotonic() >= self.pending_until:
                logging.warning("微信工作线程超时后仍未返回，放弃旧任务，不重试")
                self.pending = None
                return False
            logging.warning("上次微信调用仍在返回，已跳过本次发送")
            return True
        return False

    async def run_worker(self, worker, until, *args, guard=None, timeout=None, wait_until=None):
        """Run one desktop operation while the caller holds lock."""
        timeout = self.timeout if timeout is None else timeout
        stopped, deadline = threading.Event(), min(until, time.monotonic() + timeout)
        submitted = threading.Event()
        submitted_at = None

        def active():
            return not stopped.is_set() and time.monotonic() < deadline and (guard is None or guard())

        def expired_before_submit():
            return wait_until is not None and not submitted.is_set() and time.monotonic() >= wait_until

        def submitting(ready=None):
            nonlocal submitted_at
            if not active() or ready is not None and not ready() or stopped.is_set() or time.monotonic() >= deadline:
                return False
            submitted_at = time.monotonic()
            submitted.set()
            return not stopped.is_set()

        def finished(task):
            if self.pending is task:
                self.pending = None
            if not task.cancelled():
                task.exception()  # Also collect failures after a caller timeout.

        active.deadline = deadline
        active.stopped = stopped.is_set
        active.submitting = submitting
        active.submitted = submitted
        self.pending_until = time.monotonic() + timeout + 5
        self.pending = asyncio.create_task(asyncio.to_thread(worker, *args, active))
        self.pending.add_done_callback(finished)
        try:
            result = await asyncio.wait_for(asyncio.shield(self.pending), timeout)
            if not result and expired_before_submit():
                raise SendDeferred("全屏等待到期", "fullscreen_wait_expired")
            if worker == self.send_images_with_recovery and submitted.is_set() and not result[0]:
                raise MediaUnconfirmed(round((time.monotonic() - submitted_at) * 1000))
            return result
        except MediaUnconfirmed:
            raise
        except Exception as exc:
            stopped.set()
            if isinstance(exc, TimeoutError) and expired_before_submit():
                raise SendDeferred("全屏等待到期", "fullscreen_wait_expired") from exc
            if submitted.is_set():
                logging.warning("后台消息提交后工作线程异常，发送结果待确认")
                if worker == self.send_images_with_recovery:
                    raise MediaUnconfirmed(round((time.monotonic() - submitted_at) * 1000),
                                           type(exc).__name__) from exc
            raise
        finally:
            stopped.set()
