"""T05-4: in ENTERPRISE_PG an event that records a data change is inserted in the change's own transaction (AT05-4).

Both commit or roll back together; a retry records both once; a failed event insert fails the change and nothing is
spooled; webhooks and readers act only after the commit. The file modes keep logging and dropping a failed event."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import config, event_sink, events, library, moved_store
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.repos import events as events_repo

_ENTRY = Path(__file__).parent / "data/library/library/elegoo/petg-cf.json"    # a valid sample from the catalog
_KIND = "catalog.changed"                                                       # the event the library sends


class _Forced(RuntimeError):
    """The failure injected after the event insert and before the commit."""


@pytest.fixture
def pg_events(moved_pg, monkeypatch):
    """ENTERPRISE_PG with the event store as the sink, and a record of anything sent to the audit spool."""
    config.save({"modules": {"enterprise": True}})
    assert isinstance(events.store(), events.PgEventStore)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    spooled: list[dict] = []    # every event handed to the audit spool during the test
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw))
    return spooled


def _events(kind: str) -> list[dict]:
    """Every stored event of `kind`, security kinds included."""
    from spoolwarden import audit_read
    got = events.read(limit=500, kinds=[kind], audit=audit_read.decide(None, unlocked=True))["events"]
    return [e for e in got if e["kind"] == kind]


def _catalog_events() -> list[dict]:
    return _events(_KIND)


def _local_ids() -> list[str]:
    return [row["id"] for row in library.local_list().get("entries", [])]


def _fail_after_insert(monkeypatch) -> list[int]:
    """Make every joined event insert succeed, then raise: the failure point of AT05-4. Gives the ids inserted."""
    inserted: list[int] = []    # ids the database gave the events before the forced failure
    original = events.PgEventStore._pg_join

    def joined_then_fail(self, tx, ev, at_dt, cond_tuple):
        out = original(self, tx, ev, at_dt, cond_tuple)
        assert out["id"] > 0
        inserted.append(out["id"])
        raise _Forced("forced after the event insert")

    monkeypatch.setattr(events.PgEventStore, "_pg_join", joined_then_fail)
    return inserted


def test_at05_4_rollback_after_event_insert_keeps_neither_and_retry_records_once(pg_events, monkeypatch):
    with monkeypatch.context() as m:
        inserted = _fail_after_insert(m)
        with pytest.raises(_Forced):
            library.add_local(_ENTRY.read_bytes())
        assert len(inserted) == 1
    assert _catalog_events() == []
    assert _local_ids() == []
    assert pg_events == []

    _, line = library.add_local(_ENTRY.read_bytes())
    got = _catalog_events()
    assert [(e["data"]["what"], e["data"]["entry"]) for e in got] == [("entry_added", line)]
    assert len(_local_ids()) == 1
    assert pg_events == []


def test_at05_4_raw_write_and_event_roll_back_together(pg_events):
    def change(fail: bool) -> None:
        with moved_store.write() as tx:
            library._local_table().put(tx, {"entry_id": "acme--probe", "body": {"vendor": "Acme"}})
            event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "acme--probe"})
            if fail:
                raise _Forced("after the insert, before the commit")

    with pytest.raises(_Forced):
        change(True)
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--probe") is None
    assert _catalog_events() == []

    change(False)
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--probe") is not None
    assert len(_catalog_events()) == 1


def test_failed_event_insert_fails_the_change_and_is_never_spooled(pg_events, monkeypatch):
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    def refuse(*_a, **_k):
        raise StoreUnavailable("event insert refused", reason="test")

    with monkeypatch.context() as m:
        m.setattr(events_repo, "append_via_api", refuse)
        with pytest.raises(StoreUnavailable):
            library.add_local(_ENTRY.read_bytes())
    assert _local_ids() == []
    assert pg_events == []


def test_remove_local_rolls_back_with_its_event(pg_events, monkeypatch):
    library.add_local(_ENTRY.read_bytes())
    (entry_id,) = _local_ids()
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            library.remove_local(entry_id)
    assert _local_ids() == [entry_id]
    assert [e["data"]["what"] for e in _catalog_events()] == ["entry_added"]
    assert library.remove_local(entry_id) is True
    assert [e["data"]["what"] for e in _catalog_events()] == ["entry_added", "entry_removed"]


def test_tx_event_of_a_change_is_not_spooled_on_failure(pg_events, monkeypatch):
    from spoolwarden.enterprise.store import tx as tx_module

    def refuse(self, ev):
        raise RuntimeError("event_append refused")

    with monkeypatch.context() as m:
        m.setattr(tx_module.Tx, "_append_event_sql", refuse)
        with pytest.raises(Exception):
            with moved_store.write() as tx:
                library._local_table().put(tx, {"entry_id": "acme--queued", "body": {"vendor": "Acme"}})
                tx.event(_KIND, {"type": "hub", "id": "", "name": ""}, {"type": "hub", "id": "", "name": ""},
                         {"what": "entry_added", "entry": "acme--queued"})
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--queued") is None
    assert pg_events == []


def test_webhooks_and_capture_act_only_after_commit(pg_events, monkeypatch):
    from spoolwarden import webhooks
    queued: list[int] = []      # event ids handed to the webhook queue
    monkeypatch.setattr(webhooks, "check_delivery", lambda kind, subject: True)
    monkeypatch.setattr(webhooks, "enqueue", lambda ev: queued.append(ev["id"]))

    with event_sink.capture() as seen:
        with pytest.raises(_Forced):
            with moved_store.write():
                event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"})
                raise _Forced("rolled back")
        assert queued == [] and seen == []

        with moved_store.write():
            ev = event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"})
            assert queued == [] and seen == []      # inserted, not yet committed
        assert queued == [ev["id"]] and [e["id"] for e in seen] == [ev["id"]]


def test_nested_write_joins_and_after_commit_waits_for_the_outer(pg_events):
    ran: list[str] = []     # after-commit effects in the order they ran
    with moved_store.write() as outer:
        with moved_store.write() as inner:
            assert inner is outer and moved_store.event_tx() is outer
            assert moved_store.after_commit(lambda: ran.append("inner"))
        assert ran == []
    assert ran == ["inner"] and moved_store.event_tx() is None
    assert moved_store.after_commit(lambda: None) is False


def test_file_mode_event_failure_is_still_logged_and_dropped(monkeypatch):
    class Broken:
        def write(self, *a, **k):
            raise OSError("event store not writable")

    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(Broken()))
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    monkeypatch.setattr("spoolwarden.webhooks.check_delivery", lambda kind, subject: True)
    assert moved_store.event_tx() is None
    assert event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"}) is None


# ---- the stores converted after T05-3: one case each

PERSON = {"type": "user", "id": "usr_t054", "name": "a person"}  # the actor of the registry case
STATION = "station-t054"                                          # the paired Weigh Station of the transfer case


def _count(sql: str, *args) -> int:
    with moved_store.read() as tx:
        tx.cur.execute(sql, args)
        return int(tx.cur.fetchone()[0])


def test_registry_code_rolls_back_with_its_event(pg_events, monkeypatch):
    from spoolwarden.bridge import registry
    serial = "01P00A000000054"      # a Bambu serial of this test
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            registry.set_code(serial, "12345678", actor=PERSON)
    assert _count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'S04'") == 0
    assert _events("printer.added") == []
    registry.set_code(serial, "12345678", actor=PERSON)
    assert _count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'S04'") == 1
    assert [e["subject"]["id"] for e in _events("printer.added")] == [serial]


def test_pairing_redeem_rolls_back_with_its_event(pg_events, monkeypatch):
    from spoolwarden import pairing
    pairing.make_cert("localhost", [], config.paths().etc)      # a pairing names the server's certificate
    issued = pairing.issue("phone")
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            pairing.redeem_code(issued.code)
    assert _count("SELECT count(*) FROM devices.paired_device WHERE claimed_at IS NOT NULL") == 0
    assert _events("device.paired") == []
    assert pairing.redeem_code(issued.code)
    assert _count("SELECT count(*) FROM devices.paired_device WHERE claimed_at IS NOT NULL") == 1
    assert len(_events("device.paired")) == 1


@pytest.fixture
def station(pg_events, pg_role_conn, monkeypatch):
    """A paired station with environment monitoring on."""
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "native",
                                                 "modules": {"server": True, "environment_monitoring": True,
                                                             "enterprise": True}})
    root = pg_role_conn("postgres", autocommit=True)
    root.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, scope, paired_at, claimed_at)"
                 " VALUES (%s, 'station', %s, 'station', now(), now())", (STATION, "d" * 64))
    return SimpleNamespace(device=STATION)


def _enroll_form() -> dict:
    from datetime import datetime, timedelta, timezone
    at = datetime.now(timezone.utc) - timedelta(days=1)
    return {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": at.isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100,
            "battery_policy": "fixture detector", "battery_fresh_s": 60}


def test_sensor_transfer_rolls_back_with_its_event(station, monkeypatch):
    from spoolwarden.plugins.environment_monitoring import observations
    row = observations.enroll(STATION, "workshop", _enroll_form(), {STATION})
    before = len(_events("settings.changed"))
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            observations.transfer(STATION, row["epoch"], row["revision"], "usr_t054", "usr_admin")
    assert _count("SELECT count(*) FROM monitoring.sensor_binding WHERE device = %s", STATION) == 1
    assert len(_events("settings.changed")) == before
    observations.transfer(STATION, row["epoch"], row["revision"], "usr_t054", "usr_admin")
    assert _count("SELECT count(*) FROM monitoring.sensor_binding WHERE device = %s", STATION) == 2
    assert len(_events("settings.changed")) == before + 1


# ---- review round 2: the rename plan is kept on its own; the rule journal commits inside its lock

def test_rename_plan_is_kept_when_a_move_fails_and_the_same_rename_finishes(pg_events, monkeypatch):
    from unittest.mock import Mock
    from spoolwarden import inventory_identity, inventory_port
    from spoolwarden.bridge import registry
    from spoolwarden.inventory_client import InventoryError
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: sm)
    monkeypatch.setattr(inventory_identity, "client_authority", lambda sm: None)
    registry.upsert(registry.Printer("B1", name="Before", configured=True))
    old, new = registry._slot_prefix("Before"), registry._slot_prefix("After")
    spools = {1: old + "A1", 2: old + "A2"}     # spool id -> its location as the inventory holds it
    refused = {2}                               # spool ids whose move the inventory refuses

    def update(sid, body):
        if sid in refused:
            raise InventoryError("refused")
        spools[sid] = body["location"]
        return {"id": sid, **body}

    client = Mock()
    client.list_spools.side_effect = lambda: [{"id": sid, "location": at} for sid, at in spools.items()]
    client.update_spool.side_effect = update
    with pytest.raises(registry.RenameBlocked, match="Retry the same name"):
        registry.rename("B1", "After", actor=PERSON, inventory_client=client)
    assert spools == {1: new + "A1", 2: old + "A2"}
    plan = registry.slot_rename_plan()
    assert plan is not None and (plan["old"], plan["new"]) == ("Before", "After")
    assert registry.load()["B1"].name == "Before"
    assert _events("printer.changed") == []

    refused.clear()
    assert registry.rename("B1", "After", actor=PERSON, inventory_client=client) is True
    assert spools == {1: new + "A1", 2: new + "A2"}
    assert registry.slot_rename_plan() is None
    assert registry.load()["B1"].name == "After"
    assert len(_events("printer.changed")) == 1


def test_own_write_commits_inside_an_open_write(pg_events):
    with moved_store.write() as outer:
        with moved_store.write(own=True) as inner:
            assert inner is not outer and moved_store.event_tx() is inner
            library._local_table().put(inner, {"entry_id": "acme--own", "body": {"vendor": "Acme"}})
        assert moved_store.event_tx() is outer
        with moved_store.read() as tx:
            assert library._local_table().get(tx, "acme--own") is not None


class _JournalEvents:
    """The event store the rule journal reads: events 1..head."""

    def __init__(self):
        self.head = 0       # the last event id

    def last_id(self):
        return self.head

    def oldest(self):
        return 1

    def read(self, cursor, limit):
        return {"next": self.head, "events": [{"id": i} for i in range(cursor + 1, self.head + 1)]}

    def get(self, event_id):
        return {"id": event_id}


def _rule_journal(monkeypatch):
    from dataclasses import dataclass
    from spoolwarden import rule_journal, rules

    @dataclass(frozen=True)
    class Rule:
        key: str = "rule.one"   # the rule's identifier
        enabled: bool = True    # whether it plans intents

    monkeypatch.setattr(rule_journal.rules, "matching", lambda configured, actions, event: [
        rules.Intent("rule.one", "action.one", (("level", 2),), event["id"])])
    source = _JournalEvents()
    journal = rule_journal.RuleJournal(store=source)
    monkeypatch.setattr(journal, "_rules", lambda: (None, [Rule()]))
    journal.poll()
    source.head = 1
    assert journal.poll() == 1
    return journal


def _journal_statuses(journal) -> list[str]:
    """The stored statuses, read without the journal's lock in a transaction of its own."""
    return [row["status"] for row in journal._read(journal._path(), {"pending": []})["pending"]]


def test_rule_journal_claim_commits_inside_its_lock_before_the_audit(pg_events, monkeypatch):
    journal = _rule_journal(monkeypatch)
    seen: list[tuple] = []      # (audit status, journal lock held, stored statuses) at each audit

    def audit(intent, status):
        assert moved_store.event_tx() is None
        seen.append((status, journal._lock.locked(), _journal_statuses(journal)))
        return True

    done: list = []             # intents the executor ran
    assert journal.execute_one(authorize=lambda i: True, execute=done.append, audit=audit)
    assert len(done) == 1
    assert seen == [("claimed", False, ["claimed"]), ("completed", False, ["claimed"])]
    assert _journal_statuses(journal) == []


def test_rule_journal_failed_claim_audit_leaves_a_durable_claim(pg_events, monkeypatch):
    journal = _rule_journal(monkeypatch)

    def audit(intent, status):
        raise _Forced("audit store down")

    done: list = []             # intents the executor ran
    with pytest.raises(_Forced):
        journal.execute_one(authorize=lambda i: True, execute=done.append, audit=audit)
    assert done == [] and _journal_statuses(journal) == ["claimed"]
    assert journal.poll() == 0
    assert _journal_statuses(journal) == ["claimed"]
    assert not journal.execute_one(authorize=lambda i: True, execute=done.append, audit=lambda i, s: True)


def test_battery_earlier_warning_rolls_back_with_its_cleared_mark(station, monkeypatch):
    import time
    from spoolwarden.enterprise.store.repos import operations_b
    from spoolwarden.plugins.environment_monitoring import battery, observations
    binding = observations.enroll(STATION, "workshop", _enroll_form(), {STATION})
    incident = "a" * 32         # the low-battery warning a stop left unsent
    earlier = {"sequence": 0, "epoch": binding["epoch"], "low": True, "reported_at": time.time() - 5,
               "policy": binding["battery"], "last_low_at": time.time() - 5, "pending": incident}
    with moved_store.write() as tx:
        operations_b.put_battery(tx, STATION, earlier)
    report = {"epoch": binding["epoch"], "firmware": "1.2", "sequence": 1, "sample_age_s": 0, "low": 1}
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            battery.ingest(STATION, report)
    assert battery._rows(battery._path())[STATION].get("pending") == incident
    assert _events(battery.KIND) == []
    assert battery.ingest(STATION, report) == 1
    assert "pending" not in battery._rows(battery._path())[STATION]
    assert [e["subject"]["id"] for e in _events(battery.KIND)] == [incident]
