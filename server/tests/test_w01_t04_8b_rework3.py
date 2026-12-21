"""T04-8b rework, third part: the last known start settings, ending a left-over save, and the start during an outage."""
from __future__ import annotations

import json
import threading
from unittest.mock import Mock

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, intake_history, moved_store, status
from spoolwarden.setup_console import general_tab
from spoolwarden.bridge import mapping
from spoolwarden.inventory import save_intent, save_records, save_replay
from test_w01_t04_8b_3 import SAVE_ID, UID, _lose, _save, client, pg  # noqa: F401 - helpers and fixtures

SAVED = {"server_name": "Bench", "web": {"port": 8101, "public_url": "https://hub.example.test/filament",
                                         "lan": ["192.168.7.0/24"]}}   # what the owner saved


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):      # the settings folder stays the one the database is configured in
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "spoolwarden_state"))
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


def test_the_enterprise_gate_answers_with_the_database_away(moved_unreachable, monkeypatch):
    from spoolwarden import datastore_mode
    from spoolwarden.enterprise.store import break_glass, network_lkg
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.setup_page import app, proxy
    monkeypatch.setattr(datastore_mode, "windows", lambda: False)     # the Windows Hub has no Enterprise sign-in
    monkeypatch.setattr(network_lkg, "read", lambda: {"mtls_enabled": False, "admin_allowlist": [],
                                                      "trusted_proxies": ["192.168.7.2/32"]})
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0.0, "gen": -1, "glass": False, "nets": None, "last": None})
    _write_copy(config.paths().state, SAVED)
    assert proxy.sign_in_gate() == (True, None)
    assert [str(n) for n in proxy.trusted_proxy_nets()] == ["192.168.7.2/32"]       # the last known proxies
    problem, glass = proxy.policy_read_state()
    assert isinstance(problem, StoreUnavailable) and glass
    for address, home in (("192.168.7.20", True), ("192.168.8.20", False)):         # break-glass, the saved ranges
        page = Mock(_effective_client_ip=Mock(return_value=address))
        assert app.SetupPage._lan(page, Mock()) is home


def test_a_left_over_save_is_given_up_in_checks(client, monkeypatch):
    _lose(client, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending):
        _save(client)
    assert save_intent.left_over(client) == []             # still young: the station may be sending it again
    monkeypatch.setattr(save_intent, "LEFT_OVER_S", 0)
    monkeypatch.setattr(save_intent, "_inventory", lambda: client)
    [row] = status.station_save_rows()
    number = save_records.key_of("station:one", SAVE_ID)[:save_records.SHOWN]
    assert row.action == f"save_give_up:{number}" and f"inventory end-save {number}" in row.fix
    assert save_replay.give_up(number) and not save_replay.give_up(number)
    assert save_records.holder(client, UID) is None and len(client.get("spool")) == 1
    assert _save(client).tag_refused                       # the resend links nothing


@pytest.mark.parametrize("error", [moved_store.Unreachable("away"), RuntimeError("away")])
def test_an_unread_history_is_not_no_records(monkeypatch, error):
    def fail():
        raise error
    monkeypatch.setattr(intake_history, "_ids_newest_first", fail)
    use = general_tab._history_use()
    assert use["available"] is False and use["message"] and "count" not in use


def test_a_recovery_that_keeps_failing_is_logged_once_an_hour(monkeypatch, caplog):
    mapper = mapping.Mapper(Mock())
    tries = []  # one per failed try

    def fail(serial, wait):
        tries.append(serial)
        if len(tries) < 3:
            raise moved_store.StoreError("refused")

    monkeypatch.setattr(mapping, "RECOVER_RETRY", 0)
    monkeypatch.setattr(mapper, "_recover_once", fail)
    mapper._recover("01S00A000000001", 1)
    assert len(tries) == 3 and len([r for r in caplog.records if "snapshot recovery failed" in r.getMessage()]) == 1


def test_a_short_start_keeps_waiting_after_any_error(monkeypatch):
    answers = [moved_store.StoreError("conflict"), RuntimeError("denied")]  # what the first reads raise

    def read():
        if answers:
            raise answers.pop(0)

    monkeypatch.setattr(config, "SETTINGS_RETRY_S", 0)
    monkeypatch.setattr(config, "load", read)
    stopped = threading.Event()
    config.when_settings_return(stopped.set)
    assert stopped.wait(5) and not answers


def test_home_ranges_are_the_last_known_ones_with_the_database_away(moved_unreachable):
    from spoolwarden.setup_page import proxy
    _write_copy(config.paths().state, SAVED)
    nets, damaged = proxy.home_nets()
    assert [str(n) for n in nets] == SAVED["web"]["lan"] and damaged is not None
