from contextlib import nullcontext
from threading import Event
from unittest.mock import Mock

import pytest
import wx_desktop as desktop
import wx_sender as sender


@pytest.mark.parametrize("case", ["single", "idle", "locked", "busy", "clipboard", "empty_tree",
                                  "partial", "interrupt", "human", "unknown", "enter", "changed"])
def test_text_route(monkeypatch, case):
    text = "one" if case == "single" else "one\r\n\r\n二🙂"
    window, edit, api = Mock(), Mock(), Mock()
    api.GetForegroundWindow.return_value = 7
    api.GetClipboardSequenceNumber.return_value = 9
    api.OpenClipboard.return_value = case != "clipboard"
    edit.GetValuePattern.return_value.Value = ""
    monkeypatch.setattr(desktop, "user32", api)
    monkeypatch.setattr(sender.auto, "UIAutomationInitializerInThread", nullcontext)
    monkeypatch.setattr(sender, "find_group_window", lambda *a: (7, window, False))
    monkeypatch.setattr(sender, "window_matches", lambda *a: True)
    post = Mock(return_value=True)
    monkeypatch.setattr(sender, "send_postmessage", post)
    monkeypatch.setattr(desktop, "_media_editor", lambda *a: (None if case == "empty_tree" else edit, None))
    monkeypatch.setattr(desktop, "pc_is_truly_idle", lambda *a: (case != "busy", "gamepad_active"))
    monkeypatch.setattr(desktop, "_desktop_locked", lambda: case == "locked")
    monkeypatch.setattr(desktop, "_keyboard_idle", lambda *a: True)
    monkeypatch.setattr(desktop, "_notification_blocked", lambda: None)
    monkeypatch.setattr(desktop, "human_input_stamp", lambda **kw: int(case == "human" and bool(keys)))
    monkeypatch.setattr(desktop, "send_anchor", lambda active: ("target", 10))
    confirm = Mock(return_value=case != "unknown")
    monkeypatch.setattr(desktop, "confirm_sent", confirm)
    monkeypatch.setattr(desktop, "sleep", lambda *a: None)
    saved = [(13, b"a\0\0\0"), (0xC001, b"binary")]
    monkeypatch.setattr(desktop, "_snapshot_clipboard", lambda: saved)
    write = Mock()
    monkeypatch.setattr(desktop, "_write_clipboard_items", write)
    keys = []

    def inject(events, pressed):
        code = events[0][0]
        keys.append(code)
        if code == 17:
            edit.GetValuePattern.return_value.Value = text
            if case == "changed":
                api.GetClipboardSequenceNumber.return_value += 1
            return case != "partial"
        return case != "enter"

    monkeypatch.setattr(desktop, "_send_keys", inject)
    active = Mock(return_value=True, media_idle_sec=120, stopped=lambda: False, submitted=Event())

    def submit(ready):
        if case == "interrupt" or not ready():
            return False
        active.submitted.set()
        return True

    active.submitting = submit
    result = sender.send_uia(None, "chat", "title", text, active)
    if case in ("single", "locked", "busy", "clipboard", "empty_tree"):
        assert result and post.call_count == 1 and not keys and not write.called
        return
    post.assert_not_called()
    assert write.call_args_list[0].args == ([(13, (text + "\0").encode("utf-16-le"))],)
    if case == "changed":
        assert write.call_count == 1
    else:
        assert write.call_args.args == (saved,)
    assert result == (case == "idle")
    if case in ("idle", "unknown"):
        confirm.assert_called_once_with("target", "text", 10)
    else:
        confirm.assert_not_called()
    assert keys == ([17, 8] if case in ("interrupt", "changed") else
                    [17] if case in ("partial", "human") else [17, 13])

