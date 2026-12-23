"""Usage records, pending copies and credit intents respect the current datastore decision."""
from __future__ import annotations

import io
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, demo
from spoolwarden.bridge import usage
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.bridge.klipper import usage as klipper

pytestmark = pytest.mark.datastore_record  # Each case owns its mode record.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME")  # Mode and seal probes.
SERIAL = "0948ZZ0A0000001"  # Test printer's usage directory.
ENTRY = "a" * 32  # Stable id for replay and credit checks.


def _mode(mode, **fields):
    dm.record_path().write_bytes(dm.render(dm.Record(mode=mode, **fields)))
    dm.forget_cache()


@pytest.fixture
def printer(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / dm.RECORD_NAME)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(klipper.registry, "load", lambda: {})
    _mode(dm.HOME)
    yield config.paths().state / "printers" / SERIAL
    dm.forget_cache()


def _entry():
    return {"id": ENTRY, "at": "2026-11-18T10:26:40Z", "job": "job", "grams": 12.5,
            "spool_id": 7, "slot": "A1", "observe": False}


def _seal(path):
    seal = dm.seal_path(path)
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_text("c1", encoding="utf-8")
    return seal


def _job():
    return klipper.record(SERIAL, {"job_id": "j1", "status": "completed"}, 7)


def test_home_pending_replay_and_klipper_retry_are_idempotent(printer):
    rec = _entry()
    usage._pend(SERIAL, rec)
    with usage._flocked(SERIAL):
        assert usage._drain(SERIAL)
        assert usage._drain(SERIAL)
    assert (printer / usage.FILE).read_bytes() == usage._line(rec)
    assert [e["id"] for e in usage._read(SERIAL)[0]] == [ENTRY]
    assert _job()["id"] == _job()["id"]
    assert len(klipper._read(SERIAL)) == 1


@posix_only
def test_legacy_split_allows_idempotent_klipper_record(printer):
    _mode(dm.LEGACY_SPLIT)
    assert _job()["id"] == _job()["id"]
    assert len(klipper._read(SERIAL)) == 1


def _lock_only(lock):
    with lock(SERIAL):
        pytest.fail("sealed store admitted a writer")


@posix_only
@pytest.mark.parametrize("code,relative,operation", [
    ("I22", "usage", lambda path: _lock_only(usage._flocked)),
    ("I22", "usage/2026-11.xml", lambda path: usage._set_aside(path)),
    ("I22", "usage/2026-11.xml", lambda path: usage._save(path, {"entries": [], "undone": []})),
    ("I22", "usage/2026-11.xml", lambda path: usage._store(SERIAL, _entry())),
    ("I23", "usage.jsonl", lambda path: usage._old_form(SERIAL, _entry())),
    ("I24", "usage/.migrated", lambda path: usage._write_marker(SERIAL, b"data")),
    ("I25", "usage/.pending-old", lambda path: _lock_only(usage._pend_guard)),
    ("I25", "usage/.pending-old", lambda path: usage._pend(SERIAL, _entry())),
    ("I26", "usage/.pending-old.draining", lambda path: usage._drain(SERIAL)),
    ("I27", f"usage/credit-{ENTRY}.json", lambda path: usage._pinned_credit(SERIAL, _entry(), 0, None)),
    ("I28", "usage.xml", lambda path: _job()),
])
def test_sealed_store_cannot_be_created_or_changed(printer, code, relative, operation):
    path = printer / relative
    _seal(path)
    if relative.endswith("2026-11.xml"):
        path.write_bytes(b"damaged")
    if code == "I26":
        (printer / usage.DIR / usage.PENDING).write_bytes(usage._line(_entry()))
    before = {p: p.read_bytes() for p in printer.rglob("*") if p.is_file()}
    with pytest.raises(dm.DatastoreRefused) as exc:
        operation(path)
    assert exc.value.reason == "sealed_source" and code in exc.value.detail
    assert {p: p.read_bytes() for p in printer.rglob("*") if p.is_file()} == before


@posix_only
def test_missing_record_after_warm_reads_cannot_fall_back(printer):
    usage.append(SERIAL, _entry())
    _job()
    assert usage._read(SERIAL)[0] and klipper._read(SERIAL)
    dm.record_path().unlink()
    for read in (usage._read, klipper._read):
        with pytest.raises(dm.DatastoreRefused) as exc:
            read(SERIAL)
        assert exc.value.reason == "record_missing"


@posix_only
def test_mode_change_while_waiting_for_flock(printer, monkeypatch):
    real = usage.fcntl.flock

    def change(fd, flags):
        real(fd, flags)
        if flags & usage.fcntl.LOCK_EX:
            _mode(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)

    monkeypatch.setattr(usage.fcntl, "flock", change)
    with pytest.raises(dm.DatastoreRefused) as exc:
        usage.append(SERIAL, _entry())
    assert exc.value.reason == "migrating"
    assert not (printer / usage.FILE).exists()
    assert not list((printer / usage.DIR).glob("*.xml"))


@posix_only
def test_drain_interrupted_after_rename_can_retry_once(printer, monkeypatch):
    rec = _entry()
    usage._pend(SERIAL, rec)
    draining = printer / usage.DIR / usage.DRAINING
    replace = os.replace

    def interrupt(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if dst == draining:
            _seal(printer / usage.FILE)

    with usage._flocked(SERIAL):
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", interrupt)
            with pytest.raises(dm.DatastoreRefused):
                usage._drain(SERIAL)
        assert draining.read_bytes() == usage._line(rec)
        dm.seal_path(printer / usage.FILE).unlink()
        assert usage._drain(SERIAL)
    assert not draining.exists()
    assert (printer / usage.FILE).read_bytes() == usage._line(rec)
    assert [e["id"] for e in usage._read(SERIAL)[0]] == [ENTRY]


@posix_only
def test_credit_refused_after_inventory_call_stays_pending(printer, monkeypatch):
    path = printer / usage.DIR / f"credit-{ENTRY}.json"
    calls = []

    def credit(spool, grams):
        calls.append((spool, grams))
        _seal(path)

    monkeypatch.setattr(usage, "_same_spool", lambda *args, **kwargs: None)
    monkeypatch.setattr(usage, "inventory_provider", lambda sm: SimpleNamespace(record_usage=credit))
    with pytest.raises(dm.DatastoreRefused):
        usage._pinned_credit(SERIAL, _entry(), 0, None)
    assert json.loads(path.read_bytes())["state"] == "pending"
    dm.seal_path(path).unlink()
    with pytest.raises(usage.SpoolChanged):
        usage._pinned_credit(SERIAL, _entry(), 0, None)
    assert calls == [(7, -12.5)]


@posix_only
def test_klipper_late_seal_cleans_temp_and_retry_records_once(printer, monkeypatch):
    dest = klipper._file(SERIAL)
    tmp = dest.with_name(dest.name + ".tmp")
    write = Path.write_bytes

    def interrupt(path, data):
        result = write(path, data)
        if path == tmp:
            _seal(dest)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", interrupt)
        with pytest.raises(dm.DatastoreRefused):
            _job()
    assert not tmp.exists() and not dest.exists()
    dm.seal_path(dest).unlink()
    _job()
    _job()
    assert len(klipper._read(SERIAL)) == 1


@posix_only
@pytest.mark.parametrize("relative", [
    "usage/2026-11.xml", "usage.jsonl", "usage/.migrated", "usage/.pending-old", "usage/.pending-old.draining",
])
def test_sealed_settlement_dependency_stops_before_inventory_debit(printer, monkeypatch, relative):
    monkeypatch.setattr(usage, "_now", lambda: 1_795_000_000.0)
    monkeypatch.setattr(usage.registry, "display_name", lambda p: "Office")
    monkeypatch.setattr(usage.layout, "aliases", lambda model: {})
    monkeypatch.setattr(usage, "inventory_provider", lambda sm: pytest.fail("inventory reached"))
    _seal(printer / relative)
    spools = {usage.status.location("Office", "A1"): [{"id": 7}]}
    plan = [({"id": 1}, 12.5, 0, "A1", "mapped", True)]
    with pytest.raises(dm.DatastoreRefused) as exc:
        usage._apply_settlement_plan(SERIAL, SimpleNamespace(model="H2D"), "job", "finished", plan,
                                     SimpleNamespace(calibrated=True), spools, None, None, False)
    assert exc.value.reason == "sealed_source"


def _prepare_job(monkeypatch):
    monkeypatch.setattr(usage.registry, "load", lambda: {SERIAL: SimpleNamespace(model="H2D")})
    monkeypatch.setattr(usage.registry, "display_name", lambda p: "Office")
    return {"subtask": "bracket", "mapping": [0], "outcome": "finished"}


@pytest.mark.parametrize("operation", ["list", "debit"])
def test_native_refusal_survives_inventory_transport_and_settlement(printer, monkeypatch, caplog, operation, inventory_api):
    job = _prepare_job(monkeypatch)
    client = InventoryClient("http://inventory.invalid")
    refused = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    body = json.dumps(dm.refusal_fields(refused)).encode()
    requests = []

    def unavailable(req, **kwargs):
        requests.append((req.get_method(), req.full_url))
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    monkeypatch.setattr(usage, "fetch_3mf", lambda *args: (b"slice", "bracket.3mf"))
    monkeypatch.setattr(usage, "parse_filaments", lambda data: {None: [{}]})
    monkeypatch.setattr(usage.ams, "load_map", lambda serial: SimpleNamespace(updated=1, calibrated=True, observe=False))
    monkeypatch.setattr(usage.hardware, "load", lambda: {})
    monkeypatch.setattr(usage.layout, "aliases", lambda model: {})
    plan = [({"id": 1}, 12.5, 0, "A1", "mapped", True)]
    monkeypatch.setattr(usage, "_plan_settlement", lambda *args: (plan, False))
    if operation == "debit":
        monkeypatch.setattr(client, "get", lambda path: [{"id": 7}])
        monkeypatch.setattr(usage.registry, "usage_slot_locations",
                            lambda p, rows, sm: {usage.status.location("Office", "A1"): rows})

    result = usage.settle(SERIAL, job, 100, client)
    expected = ("GET", "spool") if operation == "list" else ("PUT", "spool/7/use")
    assert requests == [(expected[0], client.base_url + inventory_api + expected[1])]
    assert [row["error"] for row in result] == [refused.reason]
    assert [row["error"] for row in usage.entries(SERIAL)] == [refused.reason]
    assert refused.reason in caplog.text and refused.action in caplog.text


@posix_only
@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}, None),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
])
def test_undo_checks_mode_before_empty_printer_scan(printer, monkeypatch, exists, mode, fields, reason):
    if exists:
        printer.parent.mkdir(parents=True, exist_ok=True)
    _mode(mode, **fields)
    if mode == dm.ENTERPRISE_PG:
        seen = []
        guard = dm.guard_store

        def spy(code, *args, **kwargs):
            seen.append((code, kwargs.get("backend")))
            return guard(code, *args, **kwargs)

        monkeypatch.setattr(dm, "guard_store", spy)
        monkeypatch.setattr(usage.usage_ledger, "find", lambda eid: [])
        with pytest.raises(usage.UsageNotFound):
            usage.undo(ENTRY, None)
        assert (dm.GUARD_GENERIC, "postgresql") in seen
    else:
        with pytest.raises(dm.DatastoreRefused) as exc:
            usage.undo(ENTRY, None)
        assert exc.value.reason == reason and exc.value.action
    assert printer.parent.exists() is exists
    if not exists and mode != dm.ENTERPRISE_PG:    # PG passes _guard_generic() and enters inventory._LOCK (creates state/)
        assert not printer.parent.parent.exists()


@posix_only
def test_missing_month_with_seal_refuses_even_after_empty_read(printer, monkeypatch):
    monkeypatch.setattr(usage, "_now", lambda: 1_795_000_000.0)
    assert usage.entries(SERIAL) == []
    month = printer / usage.DIR / "2026-11.xml"
    _seal(month)
    with pytest.raises(dm.DatastoreRefused) as exc:
        usage.entries(SERIAL)
    assert exc.value.reason == "sealed_source" and "I22" in exc.value.detail
    assert not month.exists()


@posix_only
def test_legacy_split_retries_a_sealed_month_without_losing_or_duplicating_old_lines(printer):
    _mode(dm.LEGACY_SPLIT)
    printer.mkdir(parents=True, exist_ok=True)
    raw = usage._line(_entry())
    old = printer / usage.FILE
    old.write_bytes(raw)
    seal = _seal(printer / usage.DIR / "2026-11.xml")
    with pytest.raises(dm.DatastoreRefused) as exc:
        usage._migrate(SERIAL)
    assert "I22" in exc.value.detail
    assert old.read_bytes() == raw and not (printer / usage.DIR / usage.MIGRATED).exists()
    seal.unlink()
    assert usage._migrate(SERIAL) is None
    assert (printer / usage.DIR / usage.MIGRATED).is_file()
    assert usage._migrate(SERIAL) is None
    assert [row["id"] for row in usage._read(SERIAL)[0]] == [ENTRY]
    assert old.read_bytes() == raw


@posix_only
def test_tracker_reports_refused_settlement_before_fetch_without_traceback(printer, monkeypatch, caplog):
    job = _prepare_job(monkeypatch)
    _seal(printer / usage.FILE)
    monkeypatch.setattr(usage, "fetch_3mf", lambda *args: pytest.fail("sealed settlement reached printer"))
    tracker = usage.Tracker(SimpleNamespace(add_listener=lambda fn: None), None)
    try:
        tracker._settle(SERIAL, job, 100)
    finally:
        tracker.stop()
    assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    assert not any(row.exc_info for row in caplog.records)
    assert not (printer / usage.DIR).exists()
