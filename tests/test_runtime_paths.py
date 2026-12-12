import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import runtime
import status_exporter
import wx_media


def settings_at(root, env):
    # A child imports runtime before third-party dependencies, just as bridge.py does.
    script = (
        "import json, runtime, sys; "
        "print(json.dumps([str(runtime.STATE), sys.path[:2]]))"
    )
    output = subprocess.check_output([sys.executable, "-B", "-c", script], cwd=root, env=env,
                                     creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
    return json.loads(output)


def test_dependency_order_and_state_without_a_sibling_install(tmp_path):
    shutil.copyfile(runtime.__file__, tmp_path / "runtime.py")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHONPATH", "WECHAT_BRIDGE_"))}
    for name in ("data/deps", "data/ui-runtime/deps", "first", "second"):
        (tmp_path / name).mkdir(parents=True)
    state, imports = settings_at(tmp_path, env)
    assert Path(state) == tmp_path / "data/state"
    assert list(map(Path, imports)) == [tmp_path / "data/deps", tmp_path / "data/ui-runtime/deps"]
    (tmp_path / "config.json").write_text(json.dumps({
        "dependency_dirs": ["first", "second"], "state_dir": "external-state",
    }), encoding="utf-8")
    state, imports = settings_at(tmp_path, env)
    assert Path(state) == tmp_path / "external-state"
    assert list(map(Path, imports)) == [tmp_path / "first", tmp_path / "second"]


def test_status_and_media_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(status_exporter, "DATA", tmp_path, raising=False)
    assert status_exporter._status_js_path({}) == tmp_path / "wechat-status.js"
    target = tmp_path / "host.js"
    assert status_exporter._status_js_path({"status_js_path": str(target)}) == target
    interpreter = tmp_path / "media" / "Scripts" / "python.exe"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    monkeypatch.setattr(runtime, "MEDIA_PYTHON", str(interpreter))
    assert wx_media._media_python() == interpreter
    assert wx_media._media_site_packages() == tmp_path / "media/Lib/site-packages"
