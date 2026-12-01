import importlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def no_real_desktop():
    from contextlib import ExitStack

    import wx_desktop as desktop
    import wx_sender

    with ExitStack() as stack:
        for user32 in {desktop.user32, wx_sender.user32}:
            for name in (
                "SendInput", "SetForegroundWindow", "OpenClipboard", "CloseClipboard",
                "EmptyClipboard", "GetClipboardData", "SetClipboardData",
                "EnumClipboardFormats", "GetClipboardFormatNameW", "GetClipboardSequenceNumber",
                "ShowWindow", "BringWindowToTop", "SwitchToThisWindow", "AttachThreadInput", "PostMessageW",
            ):
                stack.enter_context(patch.object(user32, name, side_effect=AssertionError(name)))
        yield


