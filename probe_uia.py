import argparse
import ctypes as c
from ctypes import wintypes as w
import json
import re

from runtime import ROOT, db_root
from wx_sender import WindowMissing, account_pids, controls, user32
import uiautomation as auto
from comtypes import COMError

def top_windows(pids):
    handles = []
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        pid = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
        if pid.value in pids:
            handles.append((hwnd, pid.value))
        return True

    user32.EnumWindows(collect, 0)
    return handles

def redact(value, title=None):
    value = re.sub(r"wxid_[\w-]+|[\w.-]+@chatroom", "[id]", value or "", flags=re.I)
    return value.replace(title, "[title]") if title else value


def show(origin, node, hwnd, pid, title=None):
    # Every UIA Name may be an unrelated private chat title.
    print(json.dumps(dict(origin=origin, HWND=hex(hwnd or 0), PID=pid, ClassName=redact(node.ClassName, title),
                          AutomationId=redact(node.AutomationId, title), Name="[title]" if node.Name else "",
                          IsIconic=bool(hwnd and user32.IsIconic(hwnd)), IsOffscreen=node.IsOffscreen),
                     ensure_ascii=False))


def probe(root, group, title):
    user32.GetForegroundWindow.restype = w.HWND
    before = user32.GetForegroundWindow(), user32.GetClipboardSequenceNumber()
    found = False
    try:
        holders, family = account_pids(root)
        print(f"DB 持有进程={sorted(holders)}，同族 PID→PPID={family}")
        with auto.UIAutomationInitializerInThread():
            for hwnd, pid in top_windows(family):
                try:
                    node = auto.ControlFromHandle(hwnd)
                    show("EnumWindows", node, hwnd, pid, title)
                    if node.AutomationId == "ChatSingleWindow" + group or node.Name == title:
                        found = True
                        edits, buttons = controls(node)
                        print(f"输入框={len(edits)} ValuePattern={[bool(n.GetValuePattern()) for n in edits]}")
                        print(f"发送按钮={len(buttons)} InvokePattern={[bool(n.GetInvokePattern()) for n in buttons]}")
                        if not edits or not buttons:
                            print("UIA 直接子节点：" + ", ".join(
                                f"{child.ControlTypeName}/{redact(child.ClassName, title)}" for child in node.GetChildren()))
                except (COMError, WindowMissing):
                    print(f"HWND={hex(hwnd)} UIA 控件暂不可读")
            try:
                children = auto.GetRootControl().GetChildren()
            except COMError:
                children = ()
            for node in children:
                try:
                    if node.ProcessId in family:
                        show("UIA root", node, node.NativeWindowHandle, node.ProcessId, title)
                except COMError:
                    continue
        if not found:
            print("目标群独立窗口未打开")
    finally:
        after = user32.GetForegroundWindow(), user32.GetClipboardSequenceNumber()
        print(f"前台 HWND {hex(before[0] or 0)} → {hex(after[0] or 0)}，剪贴板序号 {before[1]} → {after[1]}，均未变={before == after}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", help="目标会话窗标题，默认读取本机 probe_title")
    args = parser.parse_args()
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    title = args.title or config.get("probe_title")
    if not title:
        parser.error("请用 --title 指定目标会话窗标题")
    probe(db_root(config["bot_wxid"]), config["allowed_groups"][0], title)
