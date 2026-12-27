"""Words from the first lab rehearsal: a stopped database names its start, a station elsewhere its page."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, database_ask, datastore_mode as dm, enterprise, modules, readiness, storage
from spoolwarden.cli import cmd_config, config_items
from spoolwarden.enterprise.store import conninfo, datastore_probe
from spoolwarden.enterprise.store.errors import SchemaIncompatibleError, StoreBusy, StoreUnavailable
from spoolwarden.enterprise.auth.helper_client import HelperRefused
from spoolwarden.enterprise.auth.signin import factor_dispatch
from spoolwarden.helper import server as helper_server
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
    assert (START in auth_gate._root_recovery_hint(StoreUnavailable(reason="connect_failed"))) == (mode == "local")
    action = readiness.READY_ACTIONS[readiness.unreachable_id()]  # what /api/ready, the page and the app are told
    assert (START in action) == (mode == "local"), action


def test_the_address_of_a_station_elsewhere_is_sent_to_the_page(monkeypatch, capsys):
    monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset())
    monkeypatch.setattr(config, "load", lambda: {})
    item = next(i for i in config_items._ITEMS.values() if i.key == "station.url")
    assert cmd_config._set_menu_item(item, "http://station.local:5003", lambda: None)
    assert "Settings > Network" in "".join(capsys.readouterr())


REFUSED_LOGIN = 'connection failed: FATAL:  password authentication failed for user "x"'  # a server that is there
STOPPING = "connection failed: FATAL:  the database system is shutting down"  # a server that answers nobody


@pytest.mark.parametrize("failure, named", [
    (None, False),    # nothing failed for want of an answer
    (StoreUnavailable("connection refused", reason="connect_failed"), True),
    (StoreUnavailable("couldn't get a connection", reason="PoolTimeout"), True),
    (StoreUnavailable(STOPPING, reason="OperationalError"), True),
    (StoreUnavailable(REFUSED_LOGIN, reason="connect_failed"), False),
    (StoreUnavailable("no space left", reason="53100"), False),
    (StoreBusy(), False),
    (SchemaIncompatibleError("an older schema"), False),
    (HelperRefused(503, "database unavailable", code="ent_db_unavailable",
                   extra={"reason": "database_unreachable"}), True),
    (HelperRefused(503, "database unavailable", code="ent_db_unavailable"), False),
])
def test_the_page_names_the_start_from_the_failure_in_hand(monkeypatch, failure, named):
    _database(monkeypatch, "local")
    monkeypatch.setattr(dm, "switch_on_refusal", lambda: None)
    monkeypatch.setattr(enterprise, "auth_enabled", lambda: True)

    def question():    # the page answers on the event loop: nothing may wait for the database there
        raise AssertionError("the database was asked")

    monkeypatch.setattr(database_ask, "_question", question)
    monkeypatch.setattr(database_ask, "_pooled_answers", question)
    assert (START in auth_gate._root_recovery_hint(failure)) is named


def test_a_sign_in_and_the_setup_helper_carry_that_no_answer_came():
    lost = StoreUnavailable("connection refused", reason="connect_failed")
    there = StoreUnavailable(REFUSED_LOGIN, reason="connect_failed")
    for failure, gone in ((lost, True), (there, False)):
        reply = helper_server._translate_store_error(failure)
        assert (reply.extra.get("reason") == "database_unreachable") is gone, reply.extra
        assert database_ask.unanswered(factor_dispatch._store_refusal(failure)) is gone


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
    lost = StoreUnavailable("connection refused", reason="connect_failed")
    for said in (dm._binding_lines(None)[1], storage._no_answer(lost).problems[0].fix):
        assert (START in said) == (mode == "local"), said


def test_verify_and_the_storage_row_name_no_start_for_a_refused_login(monkeypatch, tmp_path):
    _database(monkeypatch, "local")
    (tmp_path / "enterprise").mkdir()
    (tmp_path / "enterprise" / "database.xml").write_text("x")
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(etc=tmp_path))

    def refuse(*a, **k):
        raise RuntimeError(REFUSED_LOGIN)

    monkeypatch.setattr(conninfo, "build_conninfo_params", refuse)    # inside the probe's own question
    found, way = dm._binding_lines(None)
    assert "refuses the Hub's login" in found and START not in way, (found, way)
    problem = storage._no_answer(StoreUnavailable(REFUSED_LOGIN, reason="OperationalError")).problems[0]
    assert "refuses the Hub's login" in problem.error and START not in problem.fix, problem
