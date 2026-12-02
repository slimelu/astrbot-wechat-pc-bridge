from contextlib import closing
import json
import sqlite3

import pytest

import configure


def test_first_run_explicit_owner_without_private_files(tmp_path, monkeypatch):
    monkeypatch.setattr(configure, "ROOT", tmp_path)
    monkeypatch.setattr(configure, "STATE", tmp_path / "data/state", raising=False)
    configure.configure("example-bot", "example-owner", 101, 202)
    settings = json.loads((tmp_path / "config.json").read_bytes())
    assert settings["owner_wxids"] == {"example-owner": 202}
    assert len(settings["ws_token"]) >= 32
    assert settings["trigger_prefix"] and settings["poll_interval_sec"] > 0
    with pytest.raises(FileExistsError):
        configure.configure("example-bot", "example-owner", 101, 202)


def test_contact_snapshot_validates_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(configure, "ROOT", tmp_path)
    monkeypatch.setattr(configure, "STATE", tmp_path / "state", raising=False)
    path = tmp_path / "contacts.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE contact(username)")
        db.execute("INSERT INTO contact VALUES('example-owner')")
    with pytest.raises(ValueError, match="联系人"):
        configure.configure("example-bot", "absent", 101, 202, contacts_db=path)
    assert not (tmp_path / "config.json").exists()
    configure.configure("example-bot", "example-owner", 101, 202, contacts_db=path)
    assert (tmp_path / "config.json").exists()


def test_no_owner_explains_prerequisite(tmp_path, monkeypatch):
    monkeypatch.setattr(configure, "ROOT", tmp_path)
    monkeypatch.setattr(configure, "STATE", tmp_path / "state", raising=False)
    with pytest.raises(ValueError, match="--owner-wxid"):
        configure.configure("example-bot")
    assert list(tmp_path.iterdir()) == []
