
import json, logging
from unittest.mock import Mock
import id_map
import runtime
from wx_reader import Reader

def test_local_compatibility_settings(tmp_path, monkeypatch):
    base = {"bot_wxid": "wxid_example_1", "bot_self_id": 10000001,
            "owner_wxids": {}, "allowed_groups": []}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(base), encoding="utf-8")
    sidecar = tmp_path / "config.local.json"
    sidecar.write_text(json.dumps({"bot_nickname": "Example-Bot",
                                   "id_map_start_id": 80000000,
                                   "bot_self_id": 999}), encoding="utf-8-sig")
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    data = tmp_path / "data"
    monkeypatch.setattr(runtime, "DATA", data)
    monkeypatch.setattr(runtime, "LOGS", data / "logs")
    monkeypatch.setattr(runtime, "TMP", data / "tmp")
    monkeypatch.setattr(runtime, "MEDIA_PYTHON", None)
    monkeypatch.setenv("TEMP", str(data / "tmp"))
    monkeypatch.setenv("TMP", str(data / "tmp"))
    monkeypatch.setattr(runtime.ctypes, "windll", Mock())
    monkeypatch.setattr(logging, "basicConfig", Mock())
    with runtime.startup() as config:
        assert (data / "bridge.lock").is_file()
        assert config["bot_self_id"] == 10000001
        ids = id_map.IdMap(":memory:", config)
        assert ids.to_num("group", "10000008@chatroom") == 80000000
        reader = Reader(tmp_path, config)
        assert reader.strip_mentions("@Example-Bot sample", "10000008@chatroom", [base["bot_wxid"]]) == "sample"
    assert json.loads(cfg.read_text(encoding="utf-8")) == base

def test_existing_id_map_keeps_recorded_ids(tmp_path):
    config = {"bot_wxid": "wxid_example_1", "bot_self_id": 10000001,
              "owner_wxids": {}, "allowed_groups": []}
    database = tmp_path / "map.sqlite3"
    original = id_map.IdMap(database, {**config, "id_map_start_id": 80000000})
    assert original.to_num("group", "10000008@chatroom") == 80000000
    original.db.close()
    reopened = id_map.IdMap(database, config)
    assert reopened.to_num("group", "10000008@chatroom") == 80000000
    assert reopened.to_num("group", "10000004@chatroom") == id_map.FIRST_ID
