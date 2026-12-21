"""The file event store (events/sqlite_backend.py, guard rows O01 O02 O03 O04b M10 M11) opens
events/ only when the database mode allows it. Every open goes through EventStore._reader or _ensure_root, which call
datastore_mode.guard_store first, at each call; a refusal keeps its reason and action and creates nothing."""
from __future__ import annotations

import logging
import os
import xml.etree.ElementTree as ET

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.events import EventStore

pytestmark = pytest.mark.datastore_record   # these tests write their own record
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2}}


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point the reader at a record in tmp_path; returns a writer: rec(mode)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode: str):
        path.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
        return path
    yield write
    dm.forget_cache()


def _write(store: EventStore) -> dict:
    return store.write("hub.started", "hub", "hub")


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_the_file_store_works_in_home_and_legacy_split(rec, tmp_path, mode):
    rec(mode)
    s = EventStore(tmp_path / "events")
    ev = _write(s)
    assert s.get(ev["id"])["kind"] == "hub.started" and s.last_id() == ev["id"]
    s.write_note("probe.xml", ET.Element("probe"))
    assert s.read_note("probe.xml") is not None


@posix_only
@pytest.mark.parametrize("mode,reason", [(dm.RECOVERY_REQUIRED, "cutover_row"), (dm.ENTERPRISE_PG, "sealed_source"),
                                         (dm.MIGRATING, "migrating")])
def test_a_refused_mode_creates_nothing_and_keeps_its_reason(rec, tmp_path, mode, reason):
    rec(mode)
    s = EventStore(tmp_path / "events")
    with pytest.raises(dm.DatastoreRefused) as e:
        _write(s)
    assert e.value.reason == reason and e.value.action
    assert not (tmp_path / "events").exists()                  # refused before the folder was made
    with pytest.raises(dm.DatastoreRefused):
        s.last_id()                                            # reads that serve data are refused too


@posix_only
def test_each_writer_and_reader_passes_the_guard_with_its_code(rec, tmp_path, monkeypatch):
    rec(dm.HOME)
    s = EventStore(tmp_path / "events")
    _write(s)
    seen = []
    real = dm.guard_store
    monkeypatch.setattr(dm, "guard_store", lambda code, path=None, **kw: seen.append((code, path)) or real(code, path, **kw))
    _write(s)                                                  # O01 month file, O02 counter, O03 conditions, M10
    s.write_note("probe.xml", ET.Element("probe"))             # O04b
    s.read_note("probe.xml")
    s.carry(99)                                                # M11 high-water
    s.conditions()                                             # O03 (and M10 heal)
    s.prune()                                                  # M11
    codes = [c for c, _ in seen]
    assert {"O01", "O04b", "M11", "O03"} <= set(codes)
    assert {p for _, p in seen} == {tmp_path / "events"}


@posix_only
def test_a_seal_that_appears_between_two_calls_refuses_the_next(rec, tmp_path):
    rec(dm.HOME)
    s = EventStore(tmp_path / "events")
    _write(s)
    dm.seal_path(tmp_path / "events").write_text("c1", encoding="utf-8")
    for call in (lambda: _write(s), s.last_id, s.conditions, lambda: s.write_note("n.xml", ET.Element("n"))):
        with pytest.raises(dm.DatastoreRefused) as e:
            call()
        assert e.value.reason == "sealed_source"


@posix_only
def test_only_the_migration_holding_the_lock_opens_the_store_in_migrating(rec, tmp_path):
    path = rec(dm.MIGRATING)
    lock = dm._take_lock_at(path)
    try:
        s = EventStore(tmp_path / "events", holder=lock)
        assert _write(s)["id"] >= 1 and s.last_id() >= 1
        with pytest.raises(dm.DatastoreRefused):
            EventStore(tmp_path / "events").last_id()
    finally:
        lock.release()


# ---- the SIEM pump: it reads the file event store, so it sees the same refusals

@posix_only
def test_the_siem_worker_logs_a_refusal_once_per_change_of_state(monkeypatch, caplog):
    from spoolwarden.enterprise.siem import pump
    monkeypatch.setattr(pump, "_refused_reason", "")
    refusal = dm.DatastoreRefused("cutover_row", mode=dm.RECOVERY_REQUIRED)
    with caplog.at_level(logging.WARNING, logger="spoolwarden.enterprise.siem"):
        for _ in range(3):
            pump._note_refusal(refusal)                        # the worker polls: still one line
        pump._note_refusal(None)                               # allowed again: one "resumed" line
        pump._note_refusal(None)
        pump._note_refusal(refusal)
    lines = [r.getMessage() for r in caplog.records]
    assert [ln.split(":")[0] for ln in lines] == ["SIEM forwarding paused", "SIEM forwarding resumed",
                                                   "SIEM forwarding paused"]
    assert dm.REASONS["cutover_row"] in lines[0] and dm.ACTIONS["cutover_row"] in lines[0]


@posix_only
def test_the_siem_worker_loop_takes_the_refusal_without_a_traceback(rec, tmp_path, monkeypatch, caplog):
    from spoolwarden.enterprise.siem import pump
    rec(dm.RECOVERY_REQUIRED)
    monkeypatch.setattr(pump, "_refused_reason", "")
    monkeypatch.setattr(pump, "_pump", lambda upto=None: EventStore(tmp_path / "events").last_id())
    monkeypatch.setattr(pump, "_maybe_anchor", lambda: None)
    monkeypatch.setattr(pump._WAKE, "wait", lambda t=None: pump._STOP.set())   # one pass, then stop
    monkeypatch.setattr(pump, "_retry_at", 0.0)
    pump._STOP.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="spoolwarden.enterprise.siem"):
            pump._worker_loop()
    finally:
        pump._STOP.clear()
    assert [r.getMessage().split(":")[0] for r in caplog.records] == ["SIEM forwarding paused"]
    assert not any(r.exc_info for r in caplog.records)


@posix_only
@pytest.mark.parametrize("on", [True, False])
def test_the_siem_status_answers_with_the_reason(rec, monkeypatch, on):
    from spoolwarden import status as status_mod
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.siem import pump
    rec(dm.RECOVERY_REQUIRED)
    monkeypatch.setattr(policy, "load_policy", lambda: {"toggles": {"siem_forwarding": on}, "siem": {}})
    st = pump.status()
    assert st["datastore_refused"]["reason"] == "cutover_row" and st["forwarding"] is on and st["failing"] is on
    assert pump.dropped_count() == 0
    if on:
        assert dm.ACTIONS["cutover_row"] in st["last_error"]
        monkeypatch.setattr(status_mod.modules, "enabled", lambda cfg: ["enterprise"])
        rows = list(status_mod.siem_rows(cfg={}))
        assert len(rows) == 1 and rows[0].key == "hub.siem-forwarding" and dm.REASONS["cutover_row"] in str(rows[0])


def test_the_siem_worker_logs_a_stopped_database_as_one_plain_line(monkeypatch, caplog):
    from spoolwarden.enterprise.siem import pump
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    passes = []  # one entry per poll: the first three find the database stopped, the fourth finds it back

    def run_pump(upto=None):
        passes.append(1)
        if len(passes) <= 3:
            raise StoreUnavailable("connection refused\n  is the server running?", reason="connect_failed")

    def wait(timeout=None):
        if len(passes) >= 4:
            pump._STOP.set()

    monkeypatch.setattr(pump, "_refused_reason", "")
    monkeypatch.setattr(pump, "_store_down", False)
    monkeypatch.setattr(pump, "_pump", run_pump)
    monkeypatch.setattr(pump, "_maybe_anchor", lambda: None)
    monkeypatch.setattr(pump._WAKE, "wait", wait)
    monkeypatch.setattr(pump, "_retry_at", 0.0)
    pump._STOP.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="spoolwarden.enterprise.siem"):
            pump._worker_loop()
    finally:
        pump._STOP.clear()
    lines = [r.getMessage() for r in caplog.records]
    assert [ln.split(":")[0] for ln in lines] == ["SIEM forwarding paused", "SIEM forwarding resumed"]
    assert "\n" not in lines[0] and "connection refused" in lines[0]
    assert not any(r.exc_info for r in caplog.records)
