"""Shared Win32 window checks."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w


@contextmanager
def dpi_context(user32):
    previous = user32.SetThreadDpiAwarenessContext(c.c_void_p(-4))
    try:
        yield
    finally:
        if previous and not hasattr(previous, "_mock_name"):
            user32.SetThreadDpiAwarenessContext(previous)


def window_matches(user32, hwnd, pid, title):
    if not hwnd or not title:
        return False
    current = w.DWORD()
    if not user32.GetWindowThreadProcessId(hwnd, c.byref(current)) or current.value != pid:
        return False
    name = c.create_unicode_buffer(len(title.encode("utf-16-le")) // 2 + 2)
    return bool(user32.GetWindowTextW(hwnd, name, len(name))) and name.value == title
