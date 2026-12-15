import ctypes
from pathlib import Path
import sys


import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DESKTOP_ROOT = ROOT.parent / ".staging-wx-image-s1b-desktop" if ROOT.name == ".staging-wx-image-s1-bridge" else ROOT
if DESKTOP_ROOT != ROOT:
    sys.path.insert(1, str(DESKTOP_ROOT))


@pytest.fixture(autouse=True)
def isolate_console_data(monkeypatch, tmp_path):
    import runtime
    import wx_desktop
    import wx_media
    import wx_reader

    for module in (runtime, wx_desktop, wx_media):
        monkeypatch.setattr(module, "DATA", tmp_path / "console")
    for module in (runtime, wx_reader):
        monkeypatch.setattr(module, "STATE", tmp_path / "state")


@pytest.fixture(scope="session", autouse=True)
def no_real_desktop():

    import wx_desktop as desktop
    import wx_sender

    def denied(*args, **kwargs):
        raise AssertionError("real desktop or audio access during test")

    with pytest.MonkeyPatch.context() as mp:
        for user32 in {desktop.user32, wx_sender.user32}:
            mp.setattr(user32, "GetForegroundWindow", lambda: 0)
            for name in (
                "SendInput", "SetForegroundWindow", "OpenClipboard", "CloseClipboard",
                "EmptyClipboard", "GetClipboardData", "SetClipboardData",
                "EnumClipboardFormats", "GetClipboardFormatNameW", "GetClipboardSequenceNumber",
                "ShowWindow", "BringWindowToTop", "SwitchToThisWindow", "AttachThreadInput", "PostMessageW",
                "SetWindowPos", "CreateWindowExW", "RegisterRawInputDevices", "PrintWindow",
            ):
                mp.setattr(user32, name, denied)
        mp.setattr(desktop, "CoCreateInstance", denied)
        mp.setattr(ctypes.windll.winmm, "waveOutOpen", denied)
        yield
    for name, module in sys.modules.copy().items():
        if name.startswith(("wx_", "onebot_", "dashboard")) or name in {"bridge", "runtime", "status_exporter", "id_map"}:
            if getattr(module, "__file__", None):
                path = Path(module.__file__).resolve()
                if name in {
                    "probe_uia", "wx_desktop", "wx_sender", "wx_voice", "wx_windows"
                }:
                    assert path == DESKTOP_ROOT / (name + ".py")
                else:
                    assert path.is_relative_to(ROOT), name
