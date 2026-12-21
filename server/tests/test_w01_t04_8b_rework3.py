"""T04-8b rework, third part: the last known start settings, ending a left-over save, and the start during an outage."""
from __future__ import annotations

import json
import threading

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config

SAVED = {"server_name": "Bench", "web": {"port": 8101, "public_url": "https://hub.example.test/filament",
                                         "lan": ["192.168.7.0/24"]}}   # what the owner saved


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setattr(config, "START_SHORT", threading.Event())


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


def test_the_hub_app_is_built_with_the_database_away(moved_unreachable):
    from spoolwarden.api import create_app
    app = create_app(object(), enabled_modules=frozenset())
    assert config.START_SHORT.is_set() and app.state.ctx.cap is not None


def test_the_web_app_is_built_with_the_database_away(moved_unreachable):
    from spoolwarden.web.app import build_app
    _write_copy(config.paths().web, SAVED)
    assert build_app(config.load_for_start(config.paths().web), sm=object()) is not None


def test_a_web_unit_without_a_copy_is_started_again(moved_unreachable, monkeypatch):
    from spoolwarden.web import __main__ as web_main
    monkeypatch.setattr(web_main, "kit_api_at_start", lambda cfg: None)
    monkeypatch.setattr(web_main.moved_store, "name_process", lambda name: None)
    monkeypatch.setattr(web_main.logging_cfg, "configure", lambda cfg: None)
    assert web_main.main() == 1            # never 2, which systemd does not restart


def test_a_short_start_ends_once_the_settings_read(monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_RETRY_S", 0)
    stopped = threading.Event()
    back = config.when_settings_return(stopped.set)
    assert stopped.wait(5) and back.is_set()


def test_the_sign_in_gate_and_home_ranges_answer_with_the_database_away(moved_unreachable):
    from spoolwarden.setup_page import proxy
    assert proxy.sign_in_gate() == (False, None)
    nets, damaged = proxy.home_nets()
    assert nets and damaged is not None
