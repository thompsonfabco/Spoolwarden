"""Usage records, pending copies and credit intents respect the current datastore decision."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, demo
from spoolwarden.bridge import usage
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
    for key in ("FK_STATE", "SPOOLWARDEN_STATE"):
        monkeypatch.setenv(key, str(tmp_path / "state"))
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
