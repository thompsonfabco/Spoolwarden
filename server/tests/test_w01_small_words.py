"""Words from the first lab rehearsal: a stopped database names its start, a station elsewhere its page."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, database_ask, datastore_mode as dm, enterprise, modules, readiness, storage
from spoolwarden.cli import cmd_config, config_items
from spoolwarden.enterprise.store import conninfo, datastore_probe
from spoolwarden.enterprise.store.errors import SchemaIncompatibleError, StoreUnavailable
from spoolwarden.events import sink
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
    monkeypatch.setattr(database_ask, "silent", lambda: True)
    assert (START in auth_gate._root_recovery_hint()) == (mode == "local")
    action = readiness.READY_ACTIONS[readiness.unreachable_id()]  # what /api/ready, the page and the app are told
    assert (START in action) == (mode == "local"), action


def test_the_address_of_a_station_elsewhere_is_sent_to_the_page(monkeypatch, capsys):
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset())
    monkeypatch.setattr(config, "load", lambda: {})
    item = next(i for i in config_items._ITEMS.values() if i.key == "station.url")
    assert cmd_config._set_menu_item(item, "http://station.local:5003", lambda: None)
    assert "Settings > Network" in "".join(capsys.readouterr())


@pytest.mark.parametrize("said, silent", [
    (None, False),    # it answers: a full disk or a missing policy is found by a later read
    (StoreUnavailable("connection refused", reason="connect_failed"), True),
    (StoreUnavailable('FATAL: password authentication failed for user "x"', reason="connect_failed"), False),
    (SchemaIncompatibleError("an older schema"), False),
])
def test_the_page_names_the_start_only_for_a_database_that_does_not_answer(monkeypatch, said, silent):
    _database(monkeypatch, "local")
    monkeypatch.setattr(dm, "switch_on_refusal", lambda: None)
    monkeypatch.setattr(enterprise, "auth_enabled", lambda: True)
    monkeypatch.setattr(sink, "enterprise_log", lambda: True)
    monkeypatch.setattr(database_ask, "_pooled_answers", lambda: False)
    monkeypatch.setattr(database_ask, "_HEARD", [])

    def question():
        if said:
            raise said

    monkeypatch.setattr(database_ask, "_question", question)
    assert (START in auth_gate._root_recovery_hint()) is silent


@pytest.mark.parametrize("name", ["setup_production_queue.js", "setup_production_work_orders.js"])
def test_every_queue_and_work_order_window_gets_the_conflict_sentence_from_one_place(name):
    text = (Path(__file__).resolve().parents[1] / "spoolwarden" / "setup_static" / name).read_text(encoding="utf-8")
    assert "import { productionApi as api, " in text


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_verify_and_the_storage_row_name_the_start_of_a_stopped_database(monkeypatch, tmp_path, mode):
    _database(monkeypatch, mode)
    (tmp_path / "enterprise").mkdir()
    (tmp_path / "enterprise" / "database.xml").write_text("x")
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(etc=tmp_path))
    monkeypatch.setattr(datastore_probe, "bound_reason", lambda *a: "database_unreachable")
    for said in (dm._binding_lines(None)[1], storage._no_answer().problems[0].fix):
        assert (START in said) == (mode == "local"), said
