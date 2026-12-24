"""Idle detection and guarded desktop image delivery."""

from concurrent.futures import Future, InvalidStateError
from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import hashlib
import json
import sqlite3
import logging
import math
import re
import struct
from queue import SimpleQueue
from subprocess import TimeoutExpired
from threading import Event, Lock, RLock, Thread
from time import monotonic, sleep, time
from wx_files import atomic_write

from comtypes import COMMETHOD, GUID, HRESULT, IUnknown, COMError, CoCreateInstance, CoInitializeEx, CoUninitialize

from runtime import DATA
from wx_sender import (
    WindowMissing, account_pids, auto, check_restored, find_group_window, controls,
    _post_click, send_anchor, MediaUnconfirmed, confirm_sent, worker_stopped, observe_foreground,
)
from wx_windows import dpi_context, window_matches
from wx_voice import VoiceGateDeferred, play_voice_pcm, virtual_mic_status, voice_device
from wx_crypto.reader_snapshot import fingerprint, message_table, snapshot
from wx_crypto.message_content import Payloads

IMAGE_GATE_REASONS = frozenset("""
    screen_locked input_active display_required gamepad_active audio_playing fullscreen_window
    fullscreen_d3d presentation_mode notification_check_error input_check_error power_check_error
    gamepad_check_error audio_check_error foreground_check_error clipboard_busy clipboard_changed
    window_missing window_changed editor_unavailable draft_or_unavailable foreground_denied
    focus_changed paste_denied enter_denied worker_busy idle_probe_timeout idle_gate manual_pause
""".split())
GATE_REASONS = IMAGE_GATE_REASONS | frozenset("""
    idle unknown sensor_unavailable virtual_mic_unavailable virtual_mic_unbound
    voice_too_long voice_interrupted capsule_missing voice_source_unavailable
    voice_database_unavailable voice_window_expiring voice_cancel_unconfirmed gate_check_error
    voice_capture_lost voice_frame_unavailable voice_playback_failed
""".split())
MAX_CLIPBOARD_BYTES = 32 * 1024 * 1024
PRESERVED_STD_FORMATS = {1, 7, 8, 13, 15, 16, 17}
_KEY_SUPPRESS_UNTIL = 0.0
_SEND_INPUT_MARK = 0x57584252
_INPUT_MONITOR = None
_INPUT_MONITOR_LOCK = RLock()


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


class RAWINPUTHEADER(c.Structure):
    _fields_ = [("dwType", w.DWORD), ("dwSize", w.DWORD), ("hDevice", w.HANDLE), ("wParam", w.WPARAM)]


class _RawMouseButtonFields(c.Structure):
    _fields_ = [("usButtonFlags", w.USHORT), ("usButtonData", w.USHORT)]


class _RawMouseButtons(c.Union):
    _anonymous_ = ("fields",)
    _fields_ = [("ulButtons", w.ULONG), ("fields", _RawMouseButtonFields)]


class RAWMOUSE(c.Structure):
    _anonymous_ = ("buttons",)
    _fields_ = [("usFlags", w.USHORT), ("buttons", _RawMouseButtons), ("ulRawButtons", w.ULONG),
                ("lLastX", w.LONG), ("lLastY", w.LONG), ("ulExtraInformation", w.ULONG)]


class RAWKEYBOARD(c.Structure):
    _fields_ = [("MakeCode", w.USHORT), ("Flags", w.USHORT), ("Reserved", w.USHORT), ("VKey", w.USHORT),
                ("Message", w.UINT), ("ExtraInformation", w.ULONG)]


class _RawInputData(c.Union):
    _fields_ = [("mouse", RAWMOUSE), ("keyboard", RAWKEYBOARD)]


class RAWINPUT(c.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("data", _RawInputData)]


class RAWINPUTDEVICE(c.Structure):
    _fields_ = [("usUsagePage", w.USHORT), ("usUsage", w.USHORT), ("dwFlags", w.DWORD), ("hwndTarget", w.HWND)]


WM_INPUT = 0x00FF
RIM_TYPEMOUSE, RIM_TYPEKEYBOARD, RIM_TYPEHID = 0, 1, 2
RID_INPUT = 0x10000003
RIDEV_REMOVE, RIDEV_INPUTSINK = 0x00000001, 0x00000100
_MOUSE_KEYBOARD = ((1, 2), (1, 6))
_SNIFF_HID = ((0x0C, 1), (1, 4), (1, 5))
_UINT_ERROR = 0xFFFFFFFF


class Gamepad(c.Structure):
    _fields_ = [("buttons", w.WORD), ("left", c.c_ubyte), ("right", c.c_ubyte),
                ("lx", w.SHORT), ("ly", w.SHORT), ("rx", w.SHORT), ("ry", w.SHORT)]


class XInputState(c.Structure):
    _fields_ = [("packet", w.DWORD), ("pad", Gamepad)]


class MonitorInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


class AudioMeter(IUnknown):
    _iid_ = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
    _methods_ = [COMMETHOD([], HRESULT, "GetPeakValue", (["out"], c.POINTER(c.c_float), "peak"))]


class AudioDevice(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [COMMETHOD([], HRESULT, "Activate", (["in"], c.POINTER(GUID), "iid"),
                           (["in"], w.DWORD, "context"), (["in"], c.c_void_p, "params"),
                           (["out"], c.POINTER(c.POINTER(IUnknown)), "interface"))]


class AudioEnumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [COMMETHOD([], HRESULT, "EnumAudioEndpoints"),
                 COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c.c_int, "flow"),
                           (["in"], c.c_int, "role"),
                           (["out"], c.POINTER(c.POINTER(AudioDevice)), "device")),
                 COMMETHOD([], HRESULT, "GetDevice", (["in"], w.LPCWSTR, "endpoint"),
                           (["out"], c.POINTER(c.POINTER(AudioDevice)), "device"))]


class AudioSessionControl2(IUnknown):
    _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
    _methods_ = [COMMETHOD([], HRESULT, "GetState", (["out"], c.POINTER(c.c_int), "state")),
                 *[COMMETHOD([], HRESULT, name) for name in (
                     "GetDisplayName", "SetDisplayName", "GetIconPath", "SetIconPath",
                     "GetGroupingParam", "SetGroupingParam", "RegisterAudioSessionNotification",
                     "UnregisterAudioSessionNotification", "GetSessionIdentifier", "GetSessionInstanceIdentifier")],
                 COMMETHOD([], HRESULT, "GetProcessId", (["out"], c.POINTER(w.DWORD), "pid"))]


class AudioSessionEnumerator(IUnknown):
    _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
    _methods_ = [COMMETHOD([], HRESULT, "GetCount", (["out"], c.POINTER(c.c_int), "count")),
                 COMMETHOD([], HRESULT, "GetSession", (["in"], c.c_int, "index"),
                           (["out"], c.POINTER(c.POINTER(IUnknown)), "session"))]


class AudioSessionManager2(IUnknown):
    _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
    _methods_ = [COMMETHOD([], HRESULT, "GetAudioSessionControl"),
                 COMMETHOD([], HRESULT, "GetSimpleAudioVolume"),
                 COMMETHOD([], HRESULT, "GetSessionEnumerator",
                           (["out"], c.POINTER(c.POINTER(AudioSessionEnumerator)), "sessions"))]


def _audio_interface(interface, endpoint=None):
    enumerator = CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), interface=AudioEnumerator)
    device = None
    try:
        try:
            device = (enumerator.GetDevice(endpoint) if endpoint is not None
                      else enumerator.GetDefaultAudioEndpoint(0, 0))
        except COMError as exc:
            if endpoint is None and exc.hresult & 0xFFFFFFFF == 0x80070490:
                return None
            raise
        return device.Activate(c.byref(interface._iid_), 23, None).QueryInterface(interface)
    finally:
        # comtypes owns Release. Do not let exception tracebacks outlive the apartment.
        del device, enumerator


def _voice_capture_manager(endpoint):
    return _audio_interface(AudioSessionManager2, endpoint)


def _voice_capture_active(manager, pids):
    if isinstance(pids, int):
        pids = (pids,)
    sessions = session = None
    try:
        sessions = manager.GetSessionEnumerator()
        for index in range(sessions.GetCount()):
            session = sessions.GetSession(index).QueryInterface(AudioSessionControl2)
            if session.GetState() == 1 and session.GetProcessId() in pids:
                return True
        return False
    finally:
        del session, sessions, manager


def _read_audio_peak():
    meter = _audio_interface(AudioMeter)
    try:
        return meter.GetPeakValue() if meter is not None else 0.0
    finally:
        del meter


def _audio_peak():
    uninit = False
    try:
        CoInitializeEx()
        uninit = True
    except OSError as exc:
        if getattr(exc, "winerror", None) != -2147417850:  # RPC_E_CHANGED_MODE: thread already in MTA
            raise
    try:
        value = _read_audio_peak()
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("invalid audio peak")
        return value
    finally:
        if uninit:
            CoUninitialize()


class KeyboardInput(c.Structure):
    _fields_ = [("key", w.WORD), ("scan", w.WORD), ("flags", w.DWORD), ("time", w.DWORD), ("extra", c.c_size_t)]


class MouseInput(c.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD), ("time", w.DWORD),
                ("extra", c.c_size_t)]


class InputData(c.Union):
    _fields_ = [("keyboard", KeyboardInput), ("mouse", MouseInput)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("data", InputData)]


user32 = c.WinDLL("user32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)
wts = c.WinDLL("wtsapi32", use_last_error=True)
power = c.WinDLL("powrprof")
dwm = c.WinDLL("dwmapi")
try:
    xinput = c.WinDLL("xinput1_4")
except OSError:
    xinput = None


def _signature(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result


_signature(kernel, "GetCurrentThreadId", w.DWORD)
_signature(kernel, "GetTickCount", w.DWORD)
_signature(wts, "WTSQuerySessionInformationW", w.BOOL, w.HANDLE, w.DWORD, c.c_int,
           c.POINTER(c.c_void_p), c.POINTER(w.DWORD))
_signature(wts, "WTSFreeMemory", None, c.c_void_p)
_signature(kernel, "GlobalAlloc", w.HGLOBAL, w.UINT, c.c_size_t)
_signature(kernel, "GlobalFree", w.HGLOBAL, w.HGLOBAL)
_signature(kernel, "GlobalLock", c.c_void_p, w.HGLOBAL)
_signature(kernel, "GlobalUnlock", w.BOOL, w.HGLOBAL)
_signature(kernel, "GlobalSize", c.c_size_t, w.HGLOBAL)
_signature(power, "CallNtPowerInformation", w.LONG, c.c_int, c.c_void_p, w.ULONG, c.c_void_p, w.ULONG)
_signature(c.windll.shell32, "SHQueryUserNotificationState", w.LONG, c.POINTER(c.c_int))
if xinput is not None:
    _signature(xinput, "XInputGetState", w.DWORD, w.DWORD, c.POINTER(XInputState))
_signature(user32, "GetLastInputInfo", w.BOOL, c.POINTER(LastInput))
_signature(user32, "GetForegroundWindow", w.HWND)
_signature(user32, "IsWindow", w.BOOL, w.HWND)
_signature(user32, "IsIconic", w.BOOL, w.HWND)
_signature(dwm, "DwmGetWindowAttribute", w.LONG, w.HWND, w.DWORD, c.c_void_p, w.DWORD)
_signature(user32, "IsZoomed", w.BOOL, w.HWND)
_signature(user32, "IsWindowVisible", w.BOOL, w.HWND)
_signature(user32, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
_signature(user32, "GetAsyncKeyState", w.SHORT, c.c_int)
_signature(user32, "RegisterRawInputDevices", w.BOOL, c.POINTER(RAWINPUTDEVICE), w.UINT, w.UINT)
_signature(user32, "GetRawInputData", w.UINT, w.HANDLE, w.UINT, c.c_void_p, c.POINTER(w.UINT), w.UINT)
_signature(user32, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
_signature(user32, "DispatchMessageW", w.LPARAM, c.POINTER(w.MSG))
_signature(user32, "DefWindowProcW", w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_signature(user32, "MsgWaitForMultipleObjectsEx", w.DWORD, w.DWORD, c.POINTER(w.HANDLE), w.DWORD, w.DWORD, w.DWORD)
_signature(user32, "SetThreadDpiAwarenessContext", c.c_void_p, c.c_void_p)
_signature(user32, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
_signature(user32, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
_signature(user32, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
_signature(user32, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
_signature(user32, "GetClientRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
_signature(user32, "GetWindow", w.HWND, w.HWND, w.UINT)
_signature(user32, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
_signature(user32, "PrintWindow", w.BOOL, w.HWND, w.HDC, w.UINT)
_signature(user32, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_signature(user32, "GetDpiForWindow", w.UINT, w.HWND)
_signature(user32, "MonitorFromWindow", w.HMONITOR, w.HWND, w.DWORD)
_signature(user32, "GetMonitorInfoW", w.BOOL, w.HMONITOR, c.POINTER(MonitorInfo))
_signature(user32, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int,
           c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
_signature(user32, "DestroyWindow", w.BOOL, w.HWND)
_signature(user32, "OpenClipboard", w.BOOL, w.HWND)
_signature(user32, "CloseClipboard", w.BOOL)
_signature(user32, "EmptyClipboard", w.BOOL)
_signature(user32, "EnumClipboardFormats", w.UINT, w.UINT)
_signature(user32, "GetClipboardFormatNameW", c.c_int, w.UINT, w.LPWSTR, c.c_int)
_signature(user32, "GetClipboardSequenceNumber", w.DWORD)
_signature(user32, "GetClipboardData", w.HANDLE, w.UINT)
_signature(user32, "SetClipboardData", w.HANDLE, w.UINT, w.HANDLE)
_signature(user32, "SetForegroundWindow", w.BOOL, w.HWND)
_signature(user32, "BringWindowToTop", w.BOOL, w.HWND)
_signature(user32, "SwitchToThisWindow", None, w.HWND, w.BOOL)
_signature(user32, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
_signature(user32, "AttachThreadInput", w.BOOL, w.DWORD, w.DWORD, w.BOOL)
_signature(user32, "SendInput", w.UINT, w.UINT, c.POINTER(Input), c.c_int)


def _raw_input_tick():
    info = LastInput(size=c.sizeof(LastInput))
    ok = user32.GetLastInputInfo(c.byref(info))
    if not ok:
        raise c.WinError(c.get_last_error())
    return info.tick, not hasattr(ok, "_mock_name")


def _register_raw_devices(usages, flags, hwnd):
    devices = (RAWINPUTDEVICE * len(usages))(*(RAWINPUTDEVICE(page, usage, flags, hwnd) for page, usage in usages))
    if not user32.RegisterRawInputDevices(devices, len(devices), c.sizeof(RAWINPUTDEVICE)):
        raise OSError(c.get_last_error(), "RegisterRawInputDevices")


def _read_raw_packet(handle):
    size = w.UINT()
    header_size = c.sizeof(RAWINPUTHEADER)
    read = user32.GetRawInputData
    if read(handle, RID_INPUT, None, c.byref(size), header_size) == _UINT_ERROR or size.value < header_size:
        return b""
    buffer = c.create_string_buffer(size.value)
    count = read(handle, RID_INPUT, buffer, c.byref(size), header_size)
    return buffer.raw[:count] if header_size <= count <= len(buffer) else b""


class _InputMonitor:
    def __init__(self):
        now_mono, now_epoch = monotonic(), time()
        self.state_file = DATA / "tmp" / "state" / "human_input.json"
        age = 0.0
        try:
            prev = json.loads(self.state_file.read_text(encoding="utf-8"))
            prev_epoch = float(prev["last_human_epoch"])
            if math.isfinite(prev_epoch) and 0.0 <= now_epoch - prev_epoch <= 86400.0 * 7:
                age = now_epoch - prev_epoch
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.last_human_mono = now_mono - age
        self.last_action_mono = self.last_human_mono
        self.last_human_epoch = now_epoch - age
        self.monitor_ready = False
        self._state_lock = RLock()
        self.stop = Event()
        self.thread = Thread(target=self.run, name="wx-input-monitor", daemon=True)
        self.anchor = None
        self.last_written_input = self.last_human_mono
        self.last_error_mono = float("-inf")
        self.next_publish = float("inf")
        self.sources = {}
        self.previous_reports = {}

    def _write_state(self, live):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.state_file, json.dumps({
            "last_human_epoch": self.last_human_epoch,
            "updated_at": time() if live else 0.0,
            "screen_locked": not live or _desktop_locked(),
        }).encode("utf-8"))

    def _publish(self):
        with self._state_lock:
            now = monotonic()
            self.next_publish = now + 5.0
            try:
                self._write_state(True)
                self.last_written_input = self.last_human_mono
            except OSError as exc:
                self.last_error_mono = now
                logging.warning("真人输入状态写入失败 (%s)", exc)

    def _invalidate_state(self, *, preserve_last=False):
        with self._state_lock:
            self.monitor_ready = False
            try:
                if preserve_last:
                    self._write_state(False)
                else:
                    self.state_file.unlink(missing_ok=True)
            except OSError as exc:
                logging.warning("真人输入状态清理失败 (%s)", exc)

    def _mark_human(self, *, action):
        with self._state_lock:
            self.last_human_mono = monotonic()
            self.last_human_epoch = time()
            if action:
                self.last_action_mono = self.last_human_mono
            if self.monitor_ready and self.last_human_mono - max(self.last_written_input, self.last_error_mono) >= 2.0:
                self._publish()

    def _poll_cursor(self):
        point = w.POINT()
        with self._state_lock:
            valid = bool(user32.GetCursorPos(c.byref(point)))
            if valid:
                ax, ay = self.anchor or (point.x, point.y)
                moved = abs(point.x - ax) + abs(point.y - ay) >= 3
                if self.anchor is None or moved:
                    self.anchor = point.x, point.y
                pressed = any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (1, 2, 4, 5, 6))
                if moved or pressed:
                    self._mark_human(action=pressed)
            else:
                self.anchor = None
        observe_foreground()
        return valid

    def _report_changed(self, kind, device, report, baseline=None):
        key = (kind, device)
        previous = self.previous_reports.get(key, baseline)
        self.previous_reports[key] = report
        return report != previous

    def _raw_packet(self, packet, sniffing):
        header_size = c.sizeof(RAWINPUTHEADER)
        header = RAWINPUTHEADER.from_buffer_copy(packet)
        if not header_size <= header.dwSize <= len(packet):
            return
        body = packet[header_size:header.dwSize]
        kind, device = header.dwType, header.hDevice
        human = real = False
        if kind == RIM_TYPEMOUSE and len(body) >= c.sizeof(RAWMOUSE):
            mouse = RAWMOUSE.from_buffer_copy(body)
            human = real = bool(mouse.usButtonFlags)
            if sniffing:
                # Raw motion describes the packet. Only cursor polling updates idle for motion.
                delta = (mouse.lLastX, mouse.lLastY)
                moved = self._report_changed(kind, device, delta, baseline=delta) if mouse.usFlags & 1 else any(delta)
                real = real or moved
            elif mouse.lLastX or mouse.lLastY or (mouse.usFlags & 1):
                self._poll_cursor()
        elif kind == RIM_TYPEKEYBOARD and len(body) >= c.sizeof(RAWKEYBOARD):
            key = RAWKEYBOARD.from_buffer_copy(body)
            real = 1 <= key.VKey <= 0xFE
            human = (real and key.ExtraInformation != _SEND_INPUT_MARK
                     and (bool(device) or monotonic() >= _KEY_SUPPRESS_UNTIL))
        elif sniffing and kind == RIM_TYPEHID and len(body) >= 8:
            width, count = struct.unpack_from("<II", body)
            reports = body[8:8 + width * count]
            if width and count and len(reports) == width * count:
                # A new nonzero report is diagnostic only. HID usages vary by device.
                real = self._report_changed(kind, device, reports) and any(reports)
        if human:
            self._mark_human(action=True)
            observe_foreground()
        if sniffing:
            category = {RIM_TYPEMOUSE: "mouse", RIM_TYPEKEYBOARD: "keyboard", RIM_TYPEHID: "hid"}.get(kind, "other")
            counts = self.sources.setdefault(category, {"zero_noop": 0, "real_input": 0})
            counts["real_input" if real else "zero_noop"] += 1

    def run(self):
        had_desktop = self.state_file.exists()
        hwnd = None
        registered = ()
        desktop_ok = sniffing = False
        tick_changes, tick = 0, None
        status = "stopped"

        def log_sniff():
            summary = self.sources if status == "ok" else {"status": status, "packets": self.sources}
            logging.info("输入源1s嗅探: last_input_ticks=%d sources=%s", tick_changes, summary)

        try:
            hwnd = user32.CreateWindowExW(0, "STATIC", "wx_idle_sink", 0, 0, 0, 0, 0, w.HWND(-3), None, None, None)
            if not hwnd:
                raise OSError(c.get_last_error(), "CreateWindowExW")
            _register_raw_devices(_MOUSE_KEYBOARD + _SNIFF_HID, RIDEV_INPUTSINK, hwnd)
            registered = _MOUSE_KEYBOARD + _SNIFF_HID
            sniffing = True
            next_poll = monotonic()
            sniff_end = next_poll + 1.0
            msg = w.MSG()
            while not self.stop.is_set():
                now = monotonic()
                if sniffing:
                    try:
                        current_tick, _ = _raw_input_tick()
                    except OSError:
                        current_tick = None
                    if current_tick is not None:
                        tick_changes += tick is not None and tick != current_tick
                        tick = current_tick
                if now >= next_poll or (sniffing and now >= sniff_end):
                    desktop_ok = self._poll_cursor()
                    next_poll = now + 0.2
                if sniffing and now >= sniff_end:
                    _register_raw_devices(_SNIFF_HID, RIDEV_REMOVE, None)
                    registered = _MOUSE_KEYBOARD
                    status = "ok" if tick is not None else "GetLastInputInfo failed"
                    if not desktop_ok:
                        status = "GetCursorPos failed"
                        if had_desktop:
                            self._invalidate_state(preserve_last=True)
                    log_sniff()
                    sniffing = False
                    self.previous_reports.clear()
                if not sniffing:
                    if desktop_ok and (not self.monitor_ready or now >= self.next_publish):
                        self._publish()
                        self.monitor_ready = True
                        had_desktop = True
                    elif not desktop_ok and self.monitor_ready:
                        self._invalidate_state(preserve_last=True)

                for _ in range(64):
                    if not user32.PeekMessageW(c.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                        break
                    if msg.message == WM_INPUT:
                        try:
                            if packet := _read_raw_packet(msg.lParam):
                                self._raw_packet(packet, sniffing)
                        finally:
                            user32.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)
                    else:
                        user32.DispatchMessageW(c.byref(msg))

                wake_at = min(next_poll, sniff_end, now + 0.01) if sniffing else next_poll
                if self.monitor_ready:
                    wake_at = min(wake_at, self.next_publish)
                delay = max(0, math.ceil((wake_at - monotonic()) * 1000))
                # QS_ALLINPUT and MWMO_INPUTAVAILABLE wake even for an already queued message.
                if user32.MsgWaitForMultipleObjectsEx(0, None, delay, 0x04FF, 0x0004) == _UINT_ERROR:
                    raise OSError(c.get_last_error(), "MsgWaitForMultipleObjectsEx")
        except OSError as exc:
            if status in ("stopped", "ok"):
                status = str(exc)
            if not sniffing and registered:
                logging.warning("真人输入监测已停止 (%s)", exc)
        finally:
            if sniffing or not registered:
                log_sniff()
            self._invalidate_state(preserve_last=had_desktop)
            try:
                if registered:
                    _register_raw_devices(registered, RIDEV_REMOVE, None)
            except OSError as exc:
                logging.warning("Raw Input 注销失败 (%s)", exc)
            finally:
                if hwnd:
                    user32.DestroyWindow(hwnd)


def start_input_monitor():
    global _INPUT_MONITOR
    with _INPUT_MONITOR_LOCK:
        if _INPUT_MONITOR is None or not _INPUT_MONITOR.thread.is_alive():
            monitor = _InputMonitor()
            monitor.thread.start()
            _INPUT_MONITOR = monitor


def stop_input_monitor():
    global _INPUT_MONITOR
    with _INPUT_MONITOR_LOCK:
        if _INPUT_MONITOR is not None:
            _INPUT_MONITOR.stop.set()
            _INPUT_MONITOR.thread.join()
            _INPUT_MONITOR = None


def _live_monitor():
    monitor = _INPUT_MONITOR
    if monitor is not None and not monitor.thread.is_alive():
        with _INPUT_MONITOR_LOCK:
            if monitor is _INPUT_MONITOR:
                start_input_monitor()
            monitor = _INPUT_MONITOR
    return monitor


def human_input_stamp(*, monitored=False):
    monitor = _live_monitor() if monitored else _INPUT_MONITOR
    if monitor is not None and monitor.monitor_ready and monitor.thread.is_alive():
        stamps = monitor.last_human_mono, monitor.last_action_mono
        return (monitor, *stamps) if monitored else stamps
    if monitored:
        return None
    try:
        tick, valid = _raw_input_tick()
        return tick if valid else None
    except OSError:
        return None


def _keyboard_idle(min_idle_sec):
    monitor = _live_monitor()
    if monitor is None or not monitor.monitor_ready or not monitor._poll_cursor():
        return False
    return monotonic() - monitor.last_human_mono >= min_idle_sec


def _locked_idle_tick(min_idle_sec):
    # The cursor monitor may be stale or lose access on the lock screen.
    try:
        tick, valid = _raw_input_tick()
        if valid and (kernel.GetTickCount() - tick) % (1 << 32) >= min_idle_sec * 1000:
            return tick
    except OSError:
        pass
    return None


def _typing_or_click_idle(min_idle_sec, *, locked=False):
    if locked:
        return _locked_idle_tick(min_idle_sec) is not None
    monitor = _INPUT_MONITOR
    if monitor is None or not monitor.monitor_ready or not monitor.thread.is_alive():
        return _keyboard_idle(min_idle_sec)
    return monotonic() - monitor.last_action_mono >= min_idle_sec


def _display_required():
    state = w.ULONG()
    if power.CallNtPowerInformation(16, None, 0, c.byref(state), c.sizeof(state)):
        raise OSError("SystemExecutionState")
    return bool(state.value & 2)


def _gamepad_packets():
    packets = {}
    if xinput is None:
        return packets
    for index in range(4):
        state = XInputState()
        result = xinput.XInputGetState(index, c.byref(state))
        if result == 1167:  # ERROR_DEVICE_NOT_CONNECTED
            continue
        if result:
            raise OSError(result, "XInputGetState")
        pad = state.pad
        if pad.buttons or max(pad.left, pad.right) > 30 or max(map(abs, (pad.lx, pad.ly, pad.rx, pad.ry))) > 8000:
            return None
        packets[index] = state.packet
    return packets


def _gamepad_active():
    first = _gamepad_packets()
    if first is None:
        return True
    if not first:
        return False
    sleep(0.04)
    return _gamepad_packets() != first


_foreground_logged = {}
_foreground_log_lock = Lock()


def _foreground_error(reason, steps, error=None):
    key = reason, error
    with _foreground_log_lock:
        now = monotonic()
        if key in _foreground_logged and now - _foreground_logged[key] < 60:
            return "foreground_check_error"
        _foreground_logged[key] = now
    logging.info("foreground_check_error reason=%s steps=%d error=%s", reason, steps, error)
    return "foreground_check_error"


def _foreground_blocked(target):
    seen: set[int] = set()
    try:
        return _scan_foreground(target, seen)
    except OSError as exc:
        return _foreground_error("api_error", max(0, len(seen) - 1),
                                 getattr(exc, "winerror", None) or type(exc).__name__)


def _scan_foreground(target, seen):
    with dpi_context(user32):
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "screen_locked" if _session_locked() else _foreground_error("empty_hwnd", 0)
        name, rect = c.create_unicode_buffer(256), w.RECT()
        shell = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
        overlay = 0x00080000 | 0x00000020  # WS_EX_LAYERED | WS_EX_TRANSPARENT
        # Depth zero is the foreground. Hidden HWNDs count towards the hop limit.
        for depth in range(4097):
            if depth:  # Only look behind a click-through foreground overlay.
                c.set_last_error(0)
                hwnd = user32.GetWindow(hwnd, 2)  # GW_HWNDNEXT
                if not hwnd:
                    error = c.get_last_error()
                    if error:
                        return _foreground_error("api_error", depth, error)
                    return None
                if hwnd in seen:
                    return _foreground_error("zorder_cycle", depth)
            seen.add(hwnd)
            if depth and (not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
                continue
            if not user32.GetClassNameW(hwnd, name, len(name)):
                raise c.WinError(c.get_last_error())
            if name.value in shell or hwnd == target:
                if depth:
                    continue
                return None
            if user32.GetWindowLongW(hwnd, -20) & overlay == overlay:  # GWL_EXSTYLE
                continue
            if depth:
                cloaked = w.DWORD()
                if dwm.DwmGetWindowAttribute(hwnd, 14, c.byref(cloaked), c.sizeof(cloaked)) == 0 and cloaked.value:
                    continue  # DWMWA_CLOAKED windows can still have WS_VISIBLE.
            if not user32.GetWindowRect(hwnd, c.byref(rect)):
                raise c.WinError(c.get_last_error())
            if depth and (rect.left >= rect.right or rect.top >= rect.bottom):
                continue
            if depth and callable(target):
                target = target()
                if hwnd == target:
                    continue
            break
        else:
            return _foreground_error("zorder_limit", depth)
        monitor = user32.MonitorFromWindow(hwnd, 2)
        info = MonitorInfo(size=c.sizeof(MonitorInfo))
        if not monitor or not user32.GetMonitorInfoW(monitor, c.byref(info)):
            raise c.WinError(c.get_last_error())
        screen, work = info.monitor, info.work
        if (user32.IsZoomed(hwnd) and bytes(work) != bytes(screen)
                and work.left <= rect.left and rect.right <= work.right
                and work.top <= rect.top and rect.bottom <= work.bottom):
            return None
        width = min(rect.right, screen.right) - max(rect.left, screen.left)
        height = min(rect.bottom, screen.bottom) - max(rect.top, screen.top)
        if width >= (screen.right - screen.left) * 0.99 and height >= (screen.bottom - screen.top) * 0.99:
            # Maximized windows may cover the whole monitor with an auto-hidden taskbar.
            style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
            caption = 0x00C00000  # WS_CAPTION
            if (style & caption) != caption and (not callable(target) or hwnd != target()):
                return "fullscreen_window"
        return None


def _notification_blocked():
    state = c.c_int()
    if c.windll.shell32.SHQueryUserNotificationState(c.byref(state)) != 0:
        raise OSError("SHQueryUserNotificationState")
    if _session_locked():
        return "screen_locked"
    return {2: "fullscreen_window", 3: "fullscreen_d3d", 4: "presentation_mode"}.get(state.value)


def _session_locked():
    buffer, size = c.c_void_p(), w.DWORD()
    # WTS_CURRENT_SESSION, WTSSessionInfoEx.
    if not wts.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 25, c.byref(buffer), c.byref(size)):
        return False
    try:
        # The level-1 union is 8-byte aligned. Read only its numeric prefix.
        if not buffer or size.value < 20:
            return False
        level, session_flags = struct.unpack("<I12xi", c.string_at(buffer, 20))
        return level == 1 and session_flags == 0
    finally:
        wts.WTSFreeMemory(buffer)


def _desktop_locked(*, confirmed=False):
    return _session_locked()


def pc_is_truly_idle(min_idle_sec=300.0, target_hwnd=None, *, input_idle=None):
    for check, reason, error in (
        (_notification_blocked, None, "notification_check_error"),
        (lambda: not (_keyboard_idle(min_idle_sec) if input_idle is None else input_idle),
         "input_active", "input_check_error"),
        (_display_required, "display_required", "power_check_error"),
        (_gamepad_active, "gamepad_active", "gamepad_check_error"),
        (lambda: _audio_peak() > 0.015, "audio_playing", "audio_check_error"),
        (lambda: _foreground_blocked(target_hwnd), None, "foreground_check_error"),
    ):
        try:
            if blocked := check():
                return False, reason or blocked
        except Exception:
            return False, error
    return True, "idle"


def status_input(threshold, *, include_gate_reason=False):
    monitor = _INPUT_MONITOR
    alive = monitor is not None and monitor.thread.is_alive()
    idle = max(0.0, monotonic() - monitor.last_human_mono) if alive and monitor.monitor_ready else None
    input_idle = idle is not None and idle >= threshold
    ready, reason = pc_is_truly_idle(input_idle=input_idle) if input_idle or include_gate_reason else (False, "input_active")
    status = {"sensor_alive": alive, "idle_sec": round(idle, 1) if idle is not None else None,
              "can_send_media": ready}
    if include_gate_reason:
        status["media_gate_reason"] = "sensor_unavailable" if idle is None and reason == "input_active" else reason
    return status


class ClipboardBusy(OSError):
    pass


@contextmanager
def _clipboard(owner, *, attempts=1):
    for attempt in range(attempts):
        if user32.OpenClipboard(owner):
            break
        if attempt + 1 < attempts:
            sleep(0.05)
    else:
        raise ClipboardBusy("OpenClipboard")
    try:
        yield
    finally:
        user32.CloseClipboard()


def _read_hglobal(fmt, *, limit=MAX_CLIPBOARD_BYTES):
    handle = user32.GetClipboardData(fmt)
    if not handle:
        return None
    c.set_last_error(0)
    size = kernel.GlobalSize(handle)
    if fmt >= 0xC000 and size == 0 and not c.get_last_error():
        return b""  # Empty registered marker, distinct from an unreadable handle.
    if not (ptr := kernel.GlobalLock(handle)):
        return None
    try:
        if not 0 < size <= limit:
            return None
        return c.string_at(ptr, size)
    finally:
        kernel.GlobalUnlock(handle)


def _snapshot_clipboard():
    c.set_last_error(0)
    first = user32.EnumClipboardFormats(0)
    if first == 0:
        return None if c.get_last_error() else []
    formats = []
    fmt = first
    for _ in range(64):
        if not isinstance(fmt, int) or fmt <= 0:
            break
        formats.append(fmt)
        c.set_last_error(0)
        fmt = user32.EnumClipboardFormats(fmt)
    if fmt or c.get_last_error():
        return None  # Incomplete enumeration cannot be restored.
    items = []
    name_buf = c.create_unicode_buffer(128)
    remaining = MAX_CLIPBOARD_BYTES
    for fmt in formats:
        if fmt == 2 and {8, 17}.intersection(formats):
            continue  # Windows synthesizes CF_BITMAP from DIB or DIBV5.
        name = ""
        try:
            if 0xC000 <= fmt <= 0xFFFF:
                if not user32.GetClipboardFormatNameW(fmt, name_buf, len(name_buf)):
                    return None
                name = name_buf.value
            elif fmt not in PRESERVED_STD_FORMATS:
                return None
            raw = _read_hglobal(fmt, limit=remaining)
        except OSError:
            return None
        if not raw:
            return None
        if name == "Preferred DropEffect" and (len(raw) < 4 or struct.unpack_from("<I", raw)[0] & 2):
            return None  # Preserve Explorer's pending Ctrl+X operation.
        remaining -= len(raw)
        items.append((fmt, raw))
    return items if items else None


def _write_clipboard_items(items, *, restore_on_error=None):
    handles = []
    try:
        for fmt, payload in items:
            handle = kernel.GlobalAlloc(2, len(payload))
            if not handle:
                raise c.WinError(c.get_last_error())
            handles.append((fmt, handle))
            if not (ptr := kernel.GlobalLock(handle)):
                raise c.WinError(c.get_last_error())
            try:
                c.memmove(ptr, payload, len(payload))
            finally:
                kernel.GlobalUnlock(handle)
        if not user32.EmptyClipboard():
            raise c.WinError(c.get_last_error())
        try:
            for index, (fmt, handle) in enumerate(handles):
                if not user32.SetClipboardData(fmt, handle):
                    raise c.WinError(c.get_last_error())
                handles[index] = (fmt, None)  # Ownership moved to the system.
        except OSError:
            if restore_on_error is not None:
                _write_clipboard_items(restore_on_error)
            raise
    finally:
        for _, handle in handles:
            if handle:
                kernel.GlobalFree(handle)


def _send_keys(events, pressed):
    global _KEY_SUPPRESS_UNTIL
    _KEY_SUPPRESS_UNTIL = float("inf")
    try:
        arr = (Input * len(events))(*(Input(1, InputData(keyboard=KeyboardInput(
            key, 0x38 if key == 0xA5 else 0, flags, extra=_SEND_INPUT_MARK))) for key, flags in events))
        inserted = user32.SendInput(len(arr), arr, c.sizeof(Input))
        count = inserted if isinstance(inserted, int) else 0
        for key, flags in events[:max(0, min(count, len(events)))]:
            if flags & 2:
                if key in pressed:
                    pressed.remove(key)
            elif key not in pressed:
                pressed.append(key)
        return count == len(events)
    finally:
        _KEY_SUPPRESS_UNTIL = monotonic() + 0.08


def _target(root, group, title):
    with auto.UIAutomationInitializerInThread():
        try:
            return find_group_window(root, group, title, visible_only=True)[0]
        except WindowMissing:
            return None


def text_quiet(config):
    """Extra quiet mode for ordinary replies. Media always uses its own gate."""
    try:
        if config.get("pause_on_lock") and _desktop_locked():
            return True
        if config.get("quiet_text_input") and not _keyboard_idle(config.get("media_idle_sec", 120)):
            return True
        if config.get("quiet_text_fullscreen"):
            return bool(_notification_blocked() or _foreground_blocked(None))
    except OSError:
        return True
    return False


def check_send_idle(min_idle_sec, root, group, title):
    return pc_is_truly_idle(min_idle_sec, lambda: _target(root, group, title))


def media_ready(root, chat, title, active, *, restored=None):
    with auto.UIAutomationInitializerInThread():
        selected = find_group_window(root, chat, title, visible_only=True)
        if not active() or restored is not None and not check_restored(selected, restored, title):
            return False
        _, reason = _media_editor(*selected[1:])
        return not reason


def restorable_foreground(api, hwnd):
    if not hwnd or not api.IsWindow(hwnd) or api.IsIconic(hwnd):
        return False
    name = c.create_unicode_buffer(256)
    return bool(api.GetClassNameW(hwnd, name, len(name))
                and name.value not in {"Progman", "WorkerW", "Shell_TrayWnd"})


def _activate_window(target, current, idle, uia_win=None, *, restoring=False):
    def permitted():
        return user32.GetForegroundWindow() in (current, target) and idle()

    if not permitted():
        return False
    if user32.SetForegroundWindow(target) and user32.GetForegroundWindow() == target:
        return True
    if restoring or not permitted():
        return False
    _send_keys([(0xFF, 2)], [])
    cur_tid = kernel.GetCurrentThreadId()
    fg = current or user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    dst_tid = user32.GetWindowThreadProcessId(target, None)
    att_fg = att_dst = False
    try:
        att_fg = bool(isinstance(fg_tid, int) and fg_tid and fg_tid != cur_tid
                      and user32.AttachThreadInput(cur_tid, fg_tid, True))
        att_dst = bool(isinstance(dst_tid, int) and dst_tid and dst_tid not in (cur_tid, fg_tid)
                       and user32.AttachThreadInput(cur_tid, dst_tid, True))
        if not permitted():
            return False
        user32.BringWindowToTop(target)
        if not permitted():
            return False
        user32.SetForegroundWindow(target)
        if user32.GetForegroundWindow() != target and permitted():
            user32.SwitchToThisWindow(target, True)
    finally:
        try:
            if att_dst:
                user32.AttachThreadInput(cur_tid, dst_tid, False)
        finally:
            if att_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    if user32.GetForegroundWindow() != target and uia_win is not None and permitted():
        try:
            uia_win.SetFocus()
        except (COMError, OSError):
            pass
    for _ in range(4):
        if user32.GetForegroundWindow() == target:
            return True
        sleep(0.025)
    return user32.GetForegroundWindow() == target


def _restore_window(hwnd, original, above, unchanged, target_valid):
    try:
        if (not original or original == hwnd or user32.GetForegroundWindow() not in (hwnd, original)
                or not unchanged() or not target_valid()):
            return
        if user32.GetForegroundWindow() == hwnd and restorable_foreground(user32, original):
            _activate_window(original, hwnd, unchanged, restoring=True)
        # A foreground lock can reject activation. Lower the chat without injecting keys.
        if user32.GetForegroundWindow() in (hwnd, original) and unchanged() and target_valid():
            after = above if above and user32.IsWindow(above) else 1  # HWND_BOTTOM
            user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, 0x13)  # NOMOVE | NOSIZE | NOACTIVATE
    except (OSError, RuntimeError, COMError) as exc:
        logging.debug("微信独立窗归位失败 (%s)", type(exc).__name__)


def _media_editor(window, exact):
    edits, _ = controls(window)
    if len(edits) > 1 or exact and not edits:
        return None, "editor_unavailable"
    if not edits:
        return None, None  # A verified Qt window may expose no UIA children.
    edit = edits[0]
    value = edit.GetValuePattern()
    if not edit.IsEnabled or edit.IsOffscreen or value is None or value.IsReadOnly or value.Value:
        return None, "draft_or_unavailable"
    return edit, None


def _focus_editor(hwnd, edit):
    if edit is not None:
        return edit.SetFocus() is not False and bool(edit.HasKeyboardFocus)
    with dpi_context(user32):
        rect = w.RECT()
        if not user32.GetClientRect(hwnd, c.byref(rect)) or rect.right < 280 or rect.bottom < 240:
            return False
        dpi = user32.GetDpiForWindow(hwnd) or 96
    _post_click(hwnd, rect.right // 2, rect.bottom - max(35, 68 * dpi // 96))
    sleep(0.05)
    return True


def send_images(root, group, title, paths, min_idle_sec, active, *, restored=None):
    """Recheck idle status on the UI worker immediately before clipboard use."""
    if not active():
        return False, "expired"
    try:
        with auto.UIAutomationInitializerInThread():
            selected = find_group_window(root, group, title, visible_only=True)
            if restored is not None and not check_restored(selected, restored, title):
                return False, "window_changed"
            hwnd, window, exact = selected
            edit, reason = _media_editor(window, exact)
            if reason:
                return False, reason
            pid, native_title = window.ProcessId, window.Name
            suffix = paths[0].suffix.lower()
            kind = ("video" if suffix == ".mp4" else "gif" if suffix == ".gif" else
                    "image" if suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp"} else "file")
            expected = None
            if kind in ("image", "gif"):
                if len(paths) != 1:
                    return False, "image_send_error"
                with paths[0].open("rb") as stream:
                    expected = hashlib.file_digest(stream, "md5").hexdigest()
            target, before = send_anchor(active)
            sent, reason = _paste(hwnd, edit, paths, min_idle_sec, active, uia_win=window,
                          target_valid=lambda: window_matches(user32, hwnd, pid, native_title))
            if not sent:
                return False, reason
            report = {}
            if not confirm_sent(target, kind, before, report=report, expected_md5=expected):
                raise MediaUnconfirmed(**report)
            return True, "sent"
    except (WindowMissing, MediaUnconfirmed):
        raise
    except (OSError, RuntimeError, COMError, ValueError, TimeoutExpired, sqlite3.Error, KeyError) as exc:
        if getattr(active, "submitted", None) and active.submitted.is_set():
            raise MediaUnconfirmed(last_error=type(exc).__name__) from exc
        return False, "image_send_error"


def try_multiline(hwnd, window, exact, text, active, target_valid):
    """None permits background delivery only before any paste attempt."""
    threshold = active.media_idle_sec
    if not pc_is_truly_idle(threshold, hwnd)[0] or _desktop_locked():
        return None
    edit, reason = _media_editor(window, exact)
    if edit is None:
        return None if reason != "draft_or_unavailable" else False
    if not target_valid() or not active():
        return False
    target, before = send_anchor(active)
    sent, reason = _paste(hwnd, edit, text, threshold, active, uia_win=window, target_valid=target_valid)
    if sent is None:
        return None
    return sent and confirm_sent(target, "text", before)


def _paste(hwnd, edit, paths, min_idle_sec, active, uia_win=None, root=None, target_valid=lambda: True):
    text = paths if isinstance(paths, str) else None
    denied = None if text is not None else False
    if text is not None:
        if "\0" in text:
            return False, "invalid_text"
        payload = (text + "\0").encode("utf-16-le")
    else:
        payload = struct.pack("<IiiII", 20, 0, 0, 0, 1)
        payload += ("\0".join(str(p.resolve()) for p in paths) + "\0\0").encode("utf-16-le")
    ready = pc_is_truly_idle(min_idle_sec, hwnd)
    if not ready[0] or not active() or not target_valid():
        return (denied, ready[1]) if not ready[0] else (False, "expired")
    original = user32.GetForegroundWindow()
    if not original:
        return denied, "screen_locked"
    above = user32.GetWindow(hwnd, 3) if original != hwnd else None
    stamp = human_input_stamp(monitored=True)
    owner = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, w.HWND(-3), None, None, None)
    if not owner:
        raise c.WinError(c.get_last_error())

    def idle():
        return stamp is not None and _keyboard_idle(min_idle_sec) and human_input_stamp(monitored=True) == stamp

    def own_text():
        return edit.GetValuePattern().Value.replace("\r\n", "\n") == text.replace("\r\n", "\n")

    saved_items = None
    clip_seq = None
    changed = switched = False
    pressed = []
    pasted = False
    try:
        with _clipboard(owner):
            saved_items = _snapshot_clipboard()
            if saved_items is None:
                return denied, "clipboard_busy"
            if not active() or not idle() or user32.GetForegroundWindow() != original:
                return denied, "input_active"
            try:
                blocked = _notification_blocked()
            except OSError:
                return denied, "notification_check_error"
            if blocked:
                return denied, blocked
            _write_clipboard_items([(13 if text is not None else 15, payload)], restore_on_error=saved_items)
            clip_seq = user32.GetClipboardSequenceNumber()
            if not clip_seq:
                _write_clipboard_items(saved_items)
                return denied, "clipboard_changed"
            changed = True
        if not active() or not idle() or user32.GetForegroundWindow() != original:
            return denied, "input_active"
        if original != hwnd:
            switched = True
            if not _activate_window(hwnd, original, lambda: active() and target_valid() and idle(), uia_win):
                return denied, "foreground_denied"
        if user32.GetForegroundWindow() != hwnd or not active() or not target_valid() or not idle():
            return denied, "focus_changed"
        if not _focus_editor(hwnd, edit):
            return denied, "editor_unavailable"
        if not active() or not target_valid() or not idle() or user32.GetForegroundWindow() != hwnd:
            return denied, "input_active"
        if user32.GetClipboardSequenceNumber() != clip_seq:
            return denied, "clipboard_changed"
        if text is not None and (not edit.HasKeyboardFocus or edit.GetValuePattern().Value
                                 or not idle() or user32.GetForegroundWindow() != hwnd or not target_valid()):
            return False, "draft_or_unavailable"
        denied = False  # Even a partial Ctrl+V may have modified the editor.
        if worker_stopped(active) or not _send_keys([(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)], pressed):
            return False, "paste_denied"
        pasted = True
        sleep(0.30)
        if not target_valid() or user32.GetForegroundWindow() != hwnd:
            return False, "focus_changed"
        if not idle():
            return False, "input_active"
        permitted = active()
        if human_input_stamp(monitored=True) != stamp or user32.GetForegroundWindow() != hwnd:
            return False, "input_active"
        if user32.GetClipboardSequenceNumber() != clip_seq:
            return False, "clipboard_changed"
        def ready_to_enter():
            return ((text is None or own_text()) and target_valid() and (edit is None or edit.HasKeyboardFocus) and idle()
                    and user32.GetForegroundWindow() == hwnd and user32.GetClipboardSequenceNumber() == clip_seq)

        if not permitted or worker_stopped(active):
            return False, "expired"
        submit = getattr(active, "submitting", None)
        if not (submit(ready_to_enter) if submit else ready_to_enter()):
            return False, "focus_changed"
        pasted = False  # Enter may be partially injected. Never undo after this point.
        if not _send_keys([(0x0D, 0), (0x0D, 2)], pressed):
            return False, "enter_denied"
    except ClipboardBusy:
        return denied, "clipboard_busy"
    finally:
        try:
            if pasted:
                try:
                    if (not worker_stopped(active) and target_valid() and edit is not None and edit.HasKeyboardFocus
                            and idle() and user32.GetForegroundWindow() == hwnd and not worker_stopped(active)):
                        if text is not None:
                            if (own_text() and idle() and target_valid() and edit.HasKeyboardFocus
                                    and user32.GetForegroundWindow() == hwnd):
                                count = len(text.replace("\r\n", "\n"))
                                _send_keys([(0x08, 0), (0x08, 2)] * count, pressed)
                        elif not _send_keys([(0x08, 0), (0x08, 2)] * len(paths), pressed):
                            logging.warning("附件草稿清理失败")
                    else:
                        logging.warning("输入或焦点变化，未清理附件草稿")
                except (OSError, RuntimeError, COMError):
                    logging.warning("附件草稿状态不可用")
            if pressed:
                release = [(key, 2) for key in sorted(pressed, key=lambda k: k == 0x11)]
                if not _send_keys(release, pressed):
                    logging.warning("微信群图片投递后释放键盘按键失败")
        finally:
            try:
                if changed and saved_items is not None:
                    with _clipboard(owner, attempts=10):
                        if user32.GetClipboardSequenceNumber() == clip_seq:
                            _write_clipboard_items(saved_items)
            except OSError:
                logging.warning("微信群图片投递后无法恢复剪贴板")
            finally:
                try:
                    if switched and not worker_stopped(active):
                        _restore_window(hwnd, original, above, idle, target_valid)
                finally:
                    user32.DestroyWindow(owner)

    return True, "sent"


def status_voice(min_idle_sec, pids, config, *, paused=False):
    if paused:
        return False, "manual_pause"
    ready, reason = virtual_mic_status(pids, config)
    if not ready:
        return False, reason
    if _desktop_locked():
        return False, "screen_locked"
    return pc_is_truly_idle(max(30, min_idle_sec))


_VOICE_CAPTURE_LOCK = Lock()
_VOICE_CAPTURE_QUEUE = SimpleQueue()
_voice_capture_thread = None


def _capture_loop():
    # PrintWindow may hang. Keep one daemon and refuse overlapping requests.
    while True:
        _VOICE_CAPTURE_QUEUE.get()()


def _voice_frame(hwnd):
    global _voice_capture_thread
    result = Future()

    def capture():
        frame = None
        try:
            with dpi_context(user32):
                for attempt in range(2):
                    frame = _capture_voice_frame(hwnd)
                    extrema = frame.getextrema()
                    if max(hi for _, hi in extrema) - min(lo for lo, _ in extrema) >= 20:
                        break
                    frame.close()
                    frame = None
                    if attempt == 0:
                        sleep(0.015)
        except Exception:
            if frame is not None:
                frame.close()
            frame = None
        finally:
            _VOICE_CAPTURE_LOCK.release()
            try:
                result.set_result(frame)
            except InvalidStateError:  # Timed out while PrintWindow was blocked.
                if frame is not None:
                    frame.close()

    if not _VOICE_CAPTURE_LOCK.acquire(blocking=False):
        raise OSError("voice window capture is still pending")
    try:
        if _voice_capture_thread is None or not _voice_capture_thread.is_alive():
            _voice_capture_thread = Thread(target=_capture_loop, name="wx-voice-capture", daemon=True)
            _voice_capture_thread.start()
        _VOICE_CAPTURE_QUEUE.put(capture)
    except BaseException:
        _VOICE_CAPTURE_LOCK.release()
        raise
    try:
        frame = result.result(timeout=0.15)
    except TimeoutError:
        frame = None if result.cancel() else result.result()
    if frame is None:
        raise OSError("voice window capture unavailable")
    return frame


def _capture_voice_frame(hwnd):
    # Print only the verified independent chat client, never the desktop.
    from PIL import Image
    import win32gui
    import win32ui

    bounds = w.RECT()
    if not user32.GetClientRect(hwnd, c.byref(bounds)):
        raise OSError("voice client unavailable")
    width, height = bounds.right, bounds.bottom
    if width < 280 or height < 240 or width * height > 10_000_000:
        raise OSError("voice client size unsupported")
    window_dc = win32gui.GetDC(hwnd)
    if not window_dc:
        raise OSError("voice client DC unavailable")
    with ExitStack() as cleanup:
        cleanup.callback(win32gui.ReleaseDC, hwnd, window_dc)
        source = win32ui.CreateDCFromHandle(window_dc)
        bitmap = None

        @cleanup.callback
        def delete_bitmap():
            if bitmap is not None and (handle := bitmap.GetHandle()):
                win32gui.DeleteObject(handle)

        capture = source.CreateCompatibleDC()
        cleanup.callback(capture.DeleteDC)
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source, width, height)
        previous = capture.SelectObject(bitmap)
        cleanup.callback(capture.SelectObject, previous)
        if not user32.PrintWindow(hwnd, capture.GetSafeHdc(), 3):
            raise OSError("voice client capture failed")
        return Image.frombytes("RGB", (width, height), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1)


def _voice_frame_delta(before, after, dpi):
    from PIL import ImageChops

    if before.size != after.size:
        raise OSError("voice client resized during capture")
    width, height = after.size
    band = max(80, 154 * dpi // 96)
    top = max(0, height - band)
    box = (width // 4, top, 3 * width // 4, height - 5)
    area = after.crop(box)
    red, green, blue = ImageChops.difference(area, before.crop(box)).split()
    delta = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return box, area, delta.point([0] * 20 + [255] * 236)


def _voice_frame_restored(before, after, dpi):
    _, _, changed = _voice_frame_delta(before, after, dpi)
    # Permit caret and other small repaints while requiring the recording area back.
    return changed.histogram()[255] <= changed.width * changed.height // 100


def _voice_frame_before(hwnd, dpi):
    before = _voice_frame(hwnd)
    sleep(0.03)
    baseline = _voice_frame(hwnd)
    if not _voice_frame_restored(before, baseline, dpi):
        raise VoiceGateDeferred("voice_interrupted")
    return baseline


def _recording_capsule(before, after, dpi):
    box, area, changed = _voice_frame_delta(before, after, dpi)
    pixels, mask = area.load(), changed.load()
    width = after.width
    min_rows = max(5, 7 * dpi // 96)
    min_row_samples = (max(66 * dpi // 96, width // 6) + 2) // 3
    samples_x = range(0, area.width, 3)
    samples_y = range(0, area.height, 3)
    rows = []

    def is_green(rgb):
        r, g, b = rgb
        return g >= 105 and g - r >= 38 and g - b >= 15

    # The capsule must add a broad green band across adjacent central rows.
    for y in samples_y:
        green = sum(1 for x in samples_x if mask[x, y] and is_green(pixels[x, y]))
        if green >= min_row_samples:
            rows.append(y)
            if len(rows) >= min_rows:
                previous = before.crop(box).load()
                green_before = sum(is_green(previous[x, y]) for y in samples_y for x in samples_x)
                green_after = sum(is_green(pixels[x, y]) for y in samples_y for x in samples_x)
                if green_after - green_before >= min_rows * min_row_samples * 3 // 4:
                    return True
                return None
        else:
            rows.clear()
    return None


VOICE_POST_RELEASE_SETTLE_SEC = 0.45


def _voice_db_state(reader, chat, own, baseline=None, checked=None, minimum_ms=0, *, diagnostic=None):
    return _sent_state(reader, chat, own, baseline, checked, minimum_ms, diagnostic=diagnostic)


def _sent_state(reader, chat, own, baseline=None, checked=None, minimum_ms=0, *, kind="voice", expected_md5=None,
                diagnostic=None):
    local_type = {"gif": 3, "voice": 34, "text": 1, "image": 3, "video": 43, "file": (6 << 32) | 49}[kind]
    type_expr = "m.local_type" if kind == "file" else "(m.local_type & 4294967295)"
    predicate = f"{type_expr}=?"
    if kind == "gif":
        predicate = f"({predicate} OR {type_expr}=47)"
    elif kind == "video":
        predicate = f"({predicate} OR m.local_type IN (49, {(6 << 32) | 49}))"
    table = message_table(chat)
    shards = reader.shards()
    keys = reader.keys
    if ((kind == "voice" and "message/message_0.db" not in shards)
            or (baseline is not None and set(shards) != baseline.keys())):
        raise ValueError("message database shards changed")
    root = reader.root
    current = {}
    unresolved = False
    if checked is None:
        checked = {}
    for name in shards:
        if kind != "voice":
            if name not in keys:
                if baseline is None or name in baseline and name not in checked:
                    logging.warning("发信确认跳过缺密钥分片")
                    checked[name] = None
                if baseline is None:
                    current[name] = None  # Track even shards with no readable watermark.
                continue
            if baseline is not None and baseline[name] is None:
                continue
        stamp = fingerprint(root / name), fingerprint(root / (name + "-wal"))
        if stamp[0] is None or name not in keys:
            raise ValueError("message database shard unavailable")
        if baseline is not None:
            initial, previous = baseline[name]
            if stamp[0][2:] != initial[0][2:]:
                raise ValueError("message database shard replaced")
            if stamp == initial or checked.get(name) == stamp:
                continue
        with snapshot(root, name, keys, stamp) as db:
            exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()
            if baseline is None:
                row = db.execute(f"SELECT MAX(local_id) FROM {table}").fetchone() if exists else None
                current[name] = stamp, (row[0] or 0) if row else 0
                continue
            pending = False
            if exists:
                rows = db.execute(f"""SELECT n.user_name, m.message_content, m.compress_content, m.local_type
                    FROM {table} m LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id
                    WHERE m.local_id>? AND {predicate}
                    AND (n.user_name=? OR n.user_name IS NULL OR n.user_name='')""", (previous, local_type, own))
                for sender, content, compressed, stored_type in rows:
                    if kind == "video" and stored_type & 0xffffffff == 49:
                        app = Payloads(content, compressed, sender=own).node("appmsg")
                        if (app is None or (app.findtext("type") or str(stored_type >> 32)).strip() != "6"
                                or not (app.findtext("title") or "").strip().lower().endswith(".mp4")):
                            continue
                    pending = True
                    if not sender:
                        continue
                    if kind in ("image", "gif"):
                        payload = Payloads(content, compressed, sender=own)
                        tag = "emoji" if stored_type & 0xffffffff == 47 else "img"
                        if expected_md5 and not any(
                                node.get(attr, "").lower() == expected_md5
                                for node in payload.nodes(tag) for attr in ("md5", "originsourcemd5")):
                            logging.warning("md5_mismatch 微信图片可能已转码或未回填摘要 kind=%s", kind)
                    if not minimum_ms:
                        return True
                    payload = Payloads(content, compressed, sender=own)
                    voice = payload.node("voicemsg")
                    if voice is None and (message := payload.node("msg")) is not None:
                        voice = message.find("voicemsg")
                    length = voice.get("voicelength", "") if voice is not None else ""
                    if re.fullmatch(r"[0-9]{1,6}", length):
                        if int(length) >= minimum_ms:
                            return True
                        if diagnostic is not None:
                            diagnostic["actual_ms"] = max(diagnostic.get("actual_ms", 0), int(length))
            if pending:
                unresolved = True
            else:
                checked[name] = stamp
    return current if baseline is None else None if unresolved else False


def _wait_for_voice_row(reader, chat, own, baseline, minimum_ms=0):
    deadline = monotonic() + 4.5
    checked = {}
    diagnostic = {}
    error = last = None
    while monotonic() < deadline:
        diagnostic.clear()
        try:
            last = _voice_db_state(reader, chat, own, baseline, checked, minimum_ms, diagnostic=diagnostic)
            error = None
        except (OSError, ValueError, sqlite3.Error) as exc:
            error = type(exc).__name__
            last = None
        if last is True:
            return True
        sleep(0.10)
    if error:
        logging.info("voice_confirm reason=db_read_error error_type=%s", error)
    elif "actual_ms" in diagnostic:
        logging.info("voice_confirm reason=voice_duration_short actual_ms=%d minimum_ms=%d",
                        diagnostic["actual_ms"], minimum_ms)
    else:
        logging.info("voice_confirm reason=%s", "voice_row_unresolved" if last is None else "no_new_outbound_voice")
    return last


def send_voice(reader, chat, title, own, pcm, config, min_idle_sec, latest_start, active, *, restored=None):
    """Record in the verified chat and confirm the new outgoing voice row."""
    root = reader.root
    if not active():
        raise VoiceGateDeferred("manual_pause")
    if _desktop_locked():
        raise VoiceGateDeferred("screen_locked")
    idle, reason = check_send_idle(max(30, min_idle_sec), root, chat, title)
    if not idle:
        raise VoiceGateDeferred(reason)
    with auto.UIAutomationInitializerInThread(), dpi_context(user32):
        selected = find_group_window(root, chat, title, visible_only=True)
        if restored is not None and not check_restored(selected, restored, title):
            raise VoiceGateDeferred("window_changed")
        hwnd, window, exact = selected
        pid, native_title = window.ProcessId, window.Name
        device, reason = voice_device({pid}, config)
        if device is None:
            raise VoiceGateDeferred(reason)
        # The chat must be bound, but a helper process may own the live capture session.
        pids = {pid} | set(account_pids(root)[1])
        try:
            baseline = _voice_db_state(reader, chat, own)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise VoiceGateDeferred("voice_database_unavailable") from exc
        return _record_voice(reader, chat, own, hwnd, window, exact, pid, native_title,
                             device, pcm, baseline, max(30, min_idle_sec), active,
                             latest_start=latest_start, pids=pids)



def _record_voice(reader, chat, own, hwnd, window, exact, pid, title, device, pcm, baseline, threshold, active,
                  *, latest_start=float("inf"), pids=None):
    entered_at = monotonic()
    original = user32.GetForegroundWindow()
    above = user32.GetWindow(hwnd, 3)  # GW_HWNDPREV
    stamps = human_input_stamp(monitored=True)
    pressed = []
    key = 0xA5  # Right Alt extended, scan 0x38.
    reason = "voice_interrupted"
    capsule = via_capture = capture_seen = False
    capture_manager = frame_before = None
    next_check = 0.0
    held_at = playback_at = playback_ended = released_at = 0.0
    started = submitting = released = cancelled = False
    baseline_pads = _gamepad_packets()

    def target_valid():
        return window_matches(user32, hwnd, pid, title)

    def input_unchanged():
        return stamps is not None and human_input_stamp(monitored=True) == stamps

    def idle():
        return input_unchanged() and active() and target_valid() and _keyboard_idle(threshold)

    def recording_allowed():
        return (user32.GetForegroundWindow() == hwnd and idle()
                and not _notification_blocked() and not _foreground_blocked(hwnd)
                and not _display_required() and baseline_pads is not None and _gamepad_packets() == baseline_pads)

    def capture_is_active():
        if capture_manager is not None:
            try:
                return _voice_capture_active(capture_manager, pid if pids is None else pids)
            except COMError:
                pass
        return None

    def fast_allowed():
        return user32.GetForegroundWindow() == hwnd and input_unchanged() and active()

    def playback_allowed():
        nonlocal capture_seen, next_check, reason
        if reason == "voice_capture_lost":
            return False
        if not fast_allowed():
            reason = "voice_interrupted"
            return False
        now = monotonic()
        if now < next_check:
            return True
        next_check = now + 0.2
        if not recording_allowed():
            reason = "voice_interrupted"
            return False
        if capture_manager is not None:
            state = capture_is_active()
            if state is True:
                capture_seen = True
            elif capture_seen:
                reason = "voice_capture_lost"
                return False
        return True

    def watch_playback():
        if not pressed:
            return False
        if playback_allowed():
            return True
        # WinMM reset/unprepare may itself block. Cancel before the driver drains.
        finish_key()
        return False

    def recording_cleared():
        clear_frames = 0
        for _ in range(4):
            sleep(0.04)
            if not target_valid():
                return False
            restored = ((not capture_seen or capture_is_active() is False)
                        and (frame_before is None or _voice_frame_restored(frame_before, _voice_frame(hwnd), dpi)))
            clear_frames = clear_frames + 1 if restored else 0
            if clear_frames >= 3:
                return True
        return False

    def cancel_recording():
        if not target_valid() or worker_stopped(active):
            return False
        # Targeted posts leave the user's new foreground window alone.
        down = user32.PostMessageW(hwnd, 0x0100, 0x1B, 0x00010001)
        up = user32.PostMessageW(hwnd, 0x0101, 0x1B, c.c_int32(0xC0010001).value)
        # Posting is not proof of cancellation. Never wait here with Right Alt down.
        return bool(down and up and (capsule or via_capture))

    def finish_key(*, submit=False):
        nonlocal cancelled, released, released_at
        try:
            if not submit:
                cancelled = cancel_recording()
        except (OSError, RuntimeError, COMError):
            cancelled = False
        finally:
            for _ in range(3):
                try:
                    if _send_keys([(key, 3)], pressed):
                        released_at = monotonic()
                        released = submit
                        break
                except (OSError, RuntimeError, COMError):
                    continue
            else:
                logging.error("语音录制结束时右 Alt 释放未确认")
                if not submit:
                    raise VoiceGateDeferred("voice_cancel_unconfirmed", allow_text_fallback=False)

    try:
        if not original or not idle() or not _activate_window(hwnd, original, idle, window):
            raise VoiceGateDeferred("foreground_denied")
        edit, blocked = _media_editor(window, exact)
        if blocked:
            raise VoiceGateDeferred(blocked)
        if user32.GetForegroundWindow() != hwnd or not idle():
            raise VoiceGateDeferred("input_active")
        if not _focus_editor(hwnd, edit):
            raise VoiceGateDeferred("editor_unavailable")
        if monotonic() - entered_at > 0.25:
            sleep(0.2)
        if not recording_allowed() or user32.GetAsyncKeyState(key) & 0x8000:
            raise VoiceGateDeferred("input_active")
        dpi = user32.GetDpiForWindow(hwnd) or 96
        if device is not None and device.capture_endpoint:
            try:
                capture_manager = _voice_capture_manager(device.capture_endpoint)
            except COMError:
                pass
            # A session that was already active cannot attest to this key press.
            if capture_is_active() is not False:
                capture_manager = None
        try:
            frame_before = _voice_frame_before(hwnd, dpi)
        except OSError:
            if capture_manager is None:
                raise
        if not recording_allowed() or user32.GetAsyncKeyState(key) & 0x8000:
            raise VoiceGateDeferred("input_active")
        if monotonic() >= latest_start or worker_stopped(active):
            raise VoiceGateDeferred("voice_window_expiring")
        if not _send_keys([(key, 1)], pressed):
            raise VoiceGateDeferred("capsule_missing")
        started = True
        held_at = monotonic()
        deadline = held_at + 1.2
        reason = "capsule_missing"
        while monotonic() < deadline and fast_allowed():
            if monotonic() >= next_check:
                next_check = monotonic() + 0.2
                if not recording_allowed():
                    reason = "voice_interrupted"
                    break
                if capture_is_active() is True:
                    via_capture = capture_seen = True
                    break
            if frame_before is not None:
                try:
                    capsule = bool(_recording_capsule(frame_before, _voice_frame(hwnd), dpi))
                except OSError:
                    reason = "voice_frame_unavailable"
                    if capture_manager is None:
                        break
            if capsule or not fast_allowed():
                break
            sleep(0.03)
        if not recording_allowed():
            reason = "voice_interrupted"
        elif capsule or via_capture:
            reason = "voice_playback_failed"
            playback_at = monotonic()
            complete = play_voice_pcm(device, pcm, watch_playback)
            playback_ended = monotonic()
            if complete:
                reason = "voice_interrupted"
                end = monotonic() + 0.45
                while monotonic() < end and watch_playback():
                    sleep(0.025)
                if watch_playback():
                    if capture_seen:
                        still_recording = capture_is_active() is True
                    else:
                        still_recording = bool(_recording_capsule(frame_before, _voice_frame(hwnd), dpi))
                    if not still_recording:
                        reason = "voice_capture_lost"
                    elif playback_allowed() and recording_allowed():
                        submitting = True
    except VoiceGateDeferred:
        if not started:
            raise
        # After key-down only cancellation evidence and the DB can decide the outcome.
    except (OSError, ValueError, RuntimeError, COMError) as exc:
        if not started:
            raise VoiceGateDeferred("editor_unavailable") from exc
    finally:
        try:
            if pressed:
                finish_key(submit=submitting)
            if cancelled:
                try:
                    cancelled = recording_cleared()
                except (OSError, RuntimeError, COMError):
                    cancelled = False
        finally:
            capture_manager = None
            restore = True
            if released and original != hwnd:
                while True:
                    try:
                        restore = fast_allowed() and _gamepad_packets() == baseline_pads
                    except OSError:
                        restore = False
                        break
                    if not restore:
                        break
                    if monotonic() - released_at >= VOICE_POST_RELEASE_SETTLE_SEC:
                        break
                    sleep(0.025)
            if restore and not worker_stopped(active):
                _restore_window(hwnd, original, above, input_unchanged, target_valid)

    logging.info("voice_record phase=%s start=%s pre_ms=%d hold_ms=%d warmup_ms=%d play_ms=%d cancel_cleared=%s",
                 "released" if released else reason, "capture" if via_capture else "capsule" if capsule else "none",
                 round((held_at - entered_at) * 1000), round((released_at - held_at) * 1000) if released_at else -1,
                 round((playback_at - held_at) * 1000) if playback_at else -1,
                 round((playback_ended - playback_at) * 1000) if playback_ended else -1, cancelled)
    if not submitting:
        if cancelled:
            # One observation only. Even a missing row cannot rule out a delayed send.
            try:
                if _voice_db_state(reader, chat, own, baseline) is False:
                    raise VoiceGateDeferred(reason, allow_text_fallback=False)
            except (OSError, ValueError, sqlite3.Error):
                pass
        raise VoiceGateDeferred("voice_cancel_unconfirmed", allow_text_fallback=False)
    pcm_ms = round(len(pcm) * 1000 / (device.rate * device.channels * 2))
    minimum_ms = max(1, min(pcm_ms - 120, round(pcm_ms * 0.7)))
    if not released:
        # If all release attempts failed, check once without waiting with a possibly held key.
        if _voice_db_state(reader, chat, own, baseline, minimum_ms=minimum_ms) is True:
            return True
    elif _wait_for_voice_row(reader, chat, own, baseline, minimum_ms) is True:
        return True
    raise RuntimeError("voice send outcome unknown")
