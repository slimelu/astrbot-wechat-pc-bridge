"""Private Windows files and short-lived console sessions."""
import hmac
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

import win32api
import ctypes
import win32security


def restrict_file(path):
    if Path(path).is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
        raise ValueError("本地私有文件路径无效")
    handle = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        sid = win32security.GetTokenInformation(handle, win32security.TokenUser)[0]
    finally:
        handle.Close()
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, 0x1F01FF, sid)
    win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None)


def private_write(path, content, *, create=False, restrict=True, before_replace=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        if restrict:
            restrict_file(pending)
        with pending.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace and create:
            before_replace()
        if create:
            os.rename(pending, path)  # Windows refuses to replace an existing destination.
        elif path.exists() and path.name == "config.json":
            if path.is_symlink() or path.lstat().st_file_attributes & 0x400:
                raise ValueError("配置路径无效")
            # ReplaceFile preserves the destination DACL. Carry its integrity label
            # on the replacement as well, and never ignore ACL merge failures.
            label = win32security.LABEL_SECURITY_INFORMATION
            sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, label)
            sacl = sd.GetSecurityDescriptorSacl()
            if sacl and sacl.GetAceCount():
                win32security.SetNamedSecurityInfo(str(pending), win32security.SE_FILE_OBJECT,
                                                   label, None, None, None, sacl)
            replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
            replace.argtypes = [ctypes.c_wchar_p] * 3 + [ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
            if before_replace:
                before_replace()
            if not replace(str(path), str(pending), None, 0, None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            if before_replace:
                before_replace()
            os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def load_token(path):
    if not path.exists():
        try:
            private_write(path, secrets.token_urlsafe(32).encode("ascii"), create=True)
        except FileExistsError:
            pass
    restrict_file(path)
    value = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", value):
        raise ValueError("控制台凭据文件无效")
    return value


class Sessions:
    def __init__(self, token):
        self.token = token.encode("ascii")
        self.active = {}
        self.key = secrets.token_bytes(32)

    def authentic(self, value):
        return isinstance(value, str) and hmac.compare_digest(self.token, value.encode("utf-8"))

    def issue(self):
        expires = str(int(time.time()) + 8 * 3600)
        payload = expires + "." + secrets.token_urlsafe(16)
        session = payload + "." + hmac.digest(self.key, payload.encode(), "sha256").hex()
        self.active = {s: end for s, end in self.active.items() if end > time.time()}
        if len(self.active) >= 256:
            self.active.pop(next(iter(self.active)))
        self.active[session] = int(expires)
        return session

    def proof(self, value):
        return hmac.digest(self.key, b"browser:" + value.encode("ascii"), "sha256").hex()

    def valid(self, value, proof):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{10,11}\.[\w-]{22}\.[0-9a-f]{64}", value, re.ASCII):
            return False
        payload, signature = value.rsplit(".", 1)
        return (value in self.active and int(payload.split(".")[0]) > time.time()
                and hmac.compare_digest(signature, hmac.digest(self.key, payload.encode(), "sha256").hex())
                and isinstance(proof, str) and hmac.compare_digest(proof.encode(), self.proof(value).encode()))
