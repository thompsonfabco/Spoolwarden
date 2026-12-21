"""T04-8b rework, third part: the last known start settings, ending a left-over save, and the start during an outage."""
from __future__ import annotations

import json

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config

SAVED = {"server_name": "Bench", "web": {"port": 8101, "public_url": "https://hub.example.test/filament",
                                         "lan": ["192.168.7.0/24"]}}   # what the owner saved


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))


def _write_copy(folder, data):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / config.START_COPY).write_text(json.dumps(data), encoding="utf-8")


def test_a_save_keeps_only_the_start_settings(moved_pg):
    config.save({**SAVED, "reads_per_day": 5})
    stored = json.loads((config.paths().etc / config.START_COPY).read_text(encoding="utf-8"))
    assert stored == {"server_name": "Bench", "web": {"public_url": SAVED["web"]["public_url"],
                                                      "lan": SAVED["web"]["lan"]}}


def test_a_start_that_reads_the_database_keeps_a_copy_of_its_own(moved_pg, tmp_path):
    config.save(SAVED)
    config.load_for_start(tmp_path / "own")
    assert json.loads((tmp_path / "own" / config.START_COPY).read_text(encoding="utf-8"))["server_name"] == "Bench"


def test_a_start_without_the_database_uses_the_copy(moved_unreachable, tmp_path):
    _write_copy(tmp_path / "own", {**SAVED, "reads_per_day": 5})
    cfg = config.load_for_start(tmp_path / "own")
    assert cfg["server_name"] == "Bench" and cfg["web"]["public_url"] == SAVED["web"]["public_url"]
    assert cfg["web"]["port"] == 8101 and "reads_per_day" not in cfg
