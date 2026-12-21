"""The operations stores in PostgreSQL: one round trip through each module and one unreachable database."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import moved_store, operations_assurance, rule_journal, rules, work_admission, workshop_digest
from spoolwarden.core import maintenance

_NOW = 1_800_000_000.0  # a fixed wall clock for the digest schedule
_PRINTERS = {"p1": SimpleNamespace(configured=True, family="bambu")}  # one configured printer


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    return tmp_path


@dataclass(frozen=True)
class _Rule:
    key: str = "rule.one"  # the rule's identifier
    enabled: bool = True  # whether it plans intents


class _Events:
    """One event after the journal starts."""

    def __init__(self):
        self.head = 0  # last event id

    def last_id(self):
        return self.head

    def oldest(self):
        return 1

    def read(self, cursor, limit):
        return {"next": self.head, "events": [{"id": i} for i in range(cursor + 1, self.head + 1)]}

    def get(self, event_id):
        return {"id": event_id}


def _journal(monkeypatch, events):
    monkeypatch.setattr(rule_journal.rules, "matching", lambda configured, actions, event: [
        rules.Intent("rule.one", "action.one", (("level", 2),), event["id"])])
    journal = rule_journal.RuleJournal(store=events)
    monkeypatch.setattr(journal, "_rules", lambda: (None, [_Rule()]))
    return journal


def test_pg_the_rule_journal_round_trips(moved_pg, state, monkeypatch):
    events = _Events()
    journal = _journal(monkeypatch, events)
    assert journal.poll() == 0
    events.head = 2
    assert journal.poll() == 2
    done = []
    assert journal.execute_one(authorize=lambda i: True, execute=done.append, audit=lambda i, s: True)
    assert not journal.execute_one(authorize=lambda i: False, execute=done.append, audit=lambda i, s: True)
    assert [(i.event_id, i.arguments) for i in done] == [(1, (("level", 2),))]
    view = journal.overview()
    assert view["cursor"] == 2
    assert [(row["event_id"], row["status"]) for row in view["pending"]] == [(2, "denied")]
    assert journal.reconcile("rule.one", 2, authorize=lambda i: True, audit=lambda i, s: True)
    assert journal.overview()["pending"] == []


def test_an_unreachable_database_is_not_an_empty_rule_journal(moved_unreachable, state, monkeypatch):
    with pytest.raises(moved_store.Unreachable):
        _journal(monkeypatch, _Events()).overview()


def test_pg_a_digest_schedule_round_trips(moved_pg, state):
    workshop_digest.settings("owner", {"cadence": "daily"}, now=_NOW)
    workshop_digest.tick(now=_NOW + 3 * 86400)
    spec = workshop_digest.settings("owner")
    assert spec["cadence"] == "daily" and spec["start"] < spec["period"]
    assert not workshop_digest.path().exists()
    workshop_digest.settings("owner", {"cadence": "off"})
    assert workshop_digest.settings("owner") == {"cadence": "off"}


def test_an_unreachable_database_is_not_an_opted_out_digest(moved_unreachable, state):
    with pytest.raises(moved_store.Unreachable):
        workshop_digest.settings("owner")


def _loop(monkeypatch, ran):
    task = maintenance.MaintenanceTask("module.task", 3600, lambda: ran.append(1))
    monkeypatch.setattr(maintenance, "configured_tasks", lambda cfg: {task.key: task})
    return maintenance.MaintenanceLoop(config_loader=dict)


def test_pg_a_maintenance_attempt_survives_a_restart(moved_pg, state, monkeypatch):
    ran = []
    assert _loop(monkeypatch, ran).tick() == 1
    assert _loop(monkeypatch, ran).tick() == 0
    assert ran == [1]


def test_an_unreachable_database_runs_no_maintenance(moved_unreachable, state, monkeypatch):
    ran = []
    with pytest.raises(moved_store.Unreachable):
        _loop(monkeypatch, ran).tick()
    assert ran == []


def _assurance(monkeypatch, state):
    monkeypatch.setattr(operations_assurance.config, "load",
                        lambda: {"modules": {"server": True}, "inventory_backend": "native"})
    monkeypatch.setattr(operations_assurance, "authority_id", lambda cfg: "this-inventory")
    monkeypatch.setattr(operations_assurance, "native_db", lambda: state / "inventory.db")
    monkeypatch.setattr(operations_assurance.pairing, "devices", list)


def test_pg_an_assurance_sample_round_trips(moved_pg, state, monkeypatch):
    _assurance(monkeypatch, state)
    operations_assurance.activate(True)
    operations_assurance.sample()
    operations_assurance.sample()
    view = operations_assurance.report()
    assert view["enabled"] is True and len(view["samples"]) == 1
    assert view["samples"][0]["telemetry_bytes"] is None
    assert not operations_assurance.path().exists()


def test_an_unreachable_database_is_not_tracking_switched_off(moved_unreachable, state, monkeypatch):
    _assurance(monkeypatch, state)
    with pytest.raises(moved_store.Unreachable):
        operations_assurance.enabled()


def test_pg_a_command_barrier_and_the_printer_states_round_trip(moved_pg, state):
    with work_admission.command("p1"):
        pass
    work_admission.observe("p1", "bambu", "IDLE")
    rows = {"p1": {**work_admission.source("p1", marked=True), "online": True}}
    work_admission.publish(rows, rows["p1"]["observed"])
    work_admission.publish(rows, rows["p1"]["observed"])  # replaces the whole set
    work_admission.check_idle(_PRINTERS)
    with work_admission.command("p1"):
        pass
    with pytest.raises(work_admission.WorkBusy):  # the state is from before this command
        work_admission.check_idle(_PRINTERS)
    assert not list(state.glob("work-admission/*")) and not (state / "printer-maintenance-status.json").exists()


def test_an_unreachable_database_admits_no_command_and_no_maintenance(moved_unreachable, state):
    sent = []
    with pytest.raises(moved_store.Unreachable):
        with work_admission.command("p1"):
            sent.append(1)
    assert sent == []
    with pytest.raises(moved_store.Unreachable):
        work_admission.check_idle(_PRINTERS)
    assert work_admission.request_time() == 0  # as with a request file that cannot be read


def test_a_command_keeps_its_result_when_the_database_stops_before_the_closing_barrier(moved_pg, state, monkeypatch):
    with work_admission.command("printer-1"):
        monkeypatch.setattr(work_admission, "_mark_barrier",
                            lambda pid, path: (_ for _ in ()).throw(moved_store.Unreachable("gone", reason="test")))
