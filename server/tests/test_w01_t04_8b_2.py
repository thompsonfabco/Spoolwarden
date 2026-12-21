"""T04-8b part 2: the Hub settings split (S01, I04). ENTERPRISE_PG keeps the bootstrap keys in the files and the rest in
`ops.hub_document`; HOME and LEGACY_SPLIT keep the files whole."""
from __future__ import annotations

import json

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401
from spoolwarden import config, moved_store

SAVED = {"server_name": "Bench", "port": 8711, "inventory_url": "http://127.0.0.1:7000", "locations": ["Shelf"],
         "web": {"port": 8102, "public_url": "https://hub.example"}}  # one key of each kind, one section split


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    """This test's own state and settings folders."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))


def _write_file(cfg: dict) -> None:
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


def test_split_keeps_every_key_once():
    boot, moved = config.split_bootstrap(SAVED)
    assert boot == {"port": 8711, "inventory_url": "http://127.0.0.1:7000", "web": {"port": 8102}}
    assert moved == {"server_name": "Bench", "locations": ["Shelf"], "web": {"public_url": "https://hub.example"}}


def test_home_keeps_the_whole_file():
    config.save(dict(SAVED))
    on_disk = json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8"))
    assert on_disk["server_name"] == "Bench" and on_disk["web"] == SAVED["web"]
    assert config.load_bootstrap() == config.load()


def test_database_round_trip(moved_pg):
    config.save(dict(SAVED))
    on_disk = json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8"))
    assert "server_name" not in on_disk and "locations" not in on_disk and on_disk["web"] == {"port": 8102}
    got = config.load()
    assert got["server_name"] == "Bench" and got["locations"] == ["Shelf"] and got["port"] == 8711
    assert got["web"]["port"] == 8102 and got["web"]["public_url"] == "https://hub.example"


def test_file_value_of_a_database_key_is_not_read(moved_pg):
    config.save({})                             # the settings' row: without it, database keys in the files are refused
    _write_file(SAVED)
    got = config.load_raw()
    assert "server_name" not in got and got["web"] == {"port": 8102} and got["port"] == 8711


def test_unreachable(moved_unreachable):
    _write_file(SAVED)
    with pytest.raises(moved_store.Unreachable):
        config.load()
    with pytest.raises(moved_store.Unreachable):
        config.save(dict(SAVED))
    assert json.loads((config.paths().etc / "config.json").read_text(encoding="utf-8")) == SAVED
    boot = config.load_bootstrap()
    assert boot["port"] == 8711 and boot["web"] == {"port": 8102} and "server_name" not in boot
