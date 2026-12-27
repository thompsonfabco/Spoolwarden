"""Words from the first lab rehearsal: a stopped database names its start, a station elsewhere its page."""
from __future__ import annotations

import pytest

from spoolwarden import config, database_ask, datastore_mode as dm, enterprise, modules, readiness
from spoolwarden.cli import cmd_config, config_items
from spoolwarden.enterprise.store import conninfo
from spoolwarden.setup_page import auth_gate

START = "enterprise db start"  # the command that helps a stopped cluster of this machine


def _database(monkeypatch, mode):
    record = type("R", (), {"mode": dm.ENTERPRISE_PG})()
    monkeypatch.setattr(dm, "read_mode", lambda *a, **k: record)
    monkeypatch.setattr(conninfo, "load_config", lambda *a, **k: type("C", (), {"mode": mode})())
    monkeypatch.setattr(database_ask, "answers", lambda: False)


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_a_database_that_does_not_answer_names_a_start_only_on_this_machine(monkeypatch, mode):
    _database(monkeypatch, mode)
    for reason in ("away", "OperationalError", "no_answer"):
        why, fix = database_ask.say_unread(reason)
        assert (START in fix, "refused the read" in why) == (mode == "local", False), (reason, why, fix)
    monkeypatch.setattr(dm, "switch_on_refusal", lambda: None)
    monkeypatch.setattr(enterprise, "auth_enabled", lambda: True)
    assert (START in auth_gate._root_recovery_hint()) == (mode == "local")
    action = readiness.READY_ACTIONS[readiness.unreachable_id()]  # what /api/ready, the page and the app are told
    assert (START in action) == (mode == "local"), action


def test_the_address_of_a_station_elsewhere_is_sent_to_the_page(monkeypatch, capsys):
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset())
    monkeypatch.setattr(config, "load", lambda: {})
    item = next(i for i in config_items._ITEMS.values() if i.key == "station.url")
    assert cmd_config._set_menu_item(item, "http://station.local:5003", lambda: None)
    assert "Settings > Network" in "".join(capsys.readouterr())
