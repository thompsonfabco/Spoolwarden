"""Printer Care maintenance isolates refused printers without hiding failures."""
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import analytics, config, datastore_mode, demo, enterprise, modules, operational_state
from spoolwarden import printer_care as care, printer_observations
from spoolwarden.bridge import registry
from spoolwarden.core import maintenance, plugins

TASK = "printers.service-due"  # the maintenance task that the hourly loop runs
START = 1700000000  # the clock's start, epoch seconds
REFUSED = "unavailable-printer"  # the printer whose record is refused
OTHER = "independent-printer"  # the printer that must still be served


def printers(*names):
    return {name: SimpleNamespace(configured=True) for name in names}


@pytest.fixture
def schedule(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(root))
    assert config.paths().state == root
    record = tmp_path / datastore_mode.RECORD_NAME
    monkeypatch.setattr(datastore_mode, "record_path", lambda: record)
    record.write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.HOME)))
    datastore_mode.forget_cache()
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: False)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: [])
    monkeypatch.setattr(modules, "enabled", lambda cfg: {"printers"})
    monkeypatch.setattr(analytics, "_collect_entries", lambda *args, **kwargs: [])
    try:
        for pid in (REFUSED, OTHER):
            assert care._path(pid).is_relative_to(root)
            assert printer_observations._path(pid).is_relative_to(root)
            care.apply(pid, "fixture", "owner", {
                "id": "00000000-0000-4000-8000-000000000071", "action": "schedule",
                "unit": "hours", "every": 10, "task": "hours", "guidance": "card",
            }, now=START - 1000)
            operational_state.write(printer_observations._guarded_path(pid),
                                    {"version": 1, "intervals": [], "busy_seconds": 7200})
        yield root
    finally:
        datastore_mode.forget_cache()


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name == "nt", reason="Windows uses fixed HOME mode")
@pytest.mark.parametrize("store", [care, printer_observations], ids=["O25", "O26"])
@pytest.mark.parametrize("shared", [False, True], ids=["member", "parent"])
@pytest.mark.parametrize("order", [(REFUSED, OTHER), (OTHER, REFUSED)])
def test_due_sweep_preserves_hourly_attempt(schedule, monkeypatch, caplog, store, shared, order):
    monkeypatch.setattr(registry, "load", lambda: printers(*order))
    elapsed = 0

    def clock():
        return START + elapsed

    monkeypatch.setattr(care, "time", SimpleNamespace(time=clock))

    def scheduler():
        return maintenance.MaintenanceLoop(clock=lambda: elapsed, wall_clock=clock,
                                           config_loader=lambda: {}, path=schedule / maintenance.FILE)

    def snapshot():
        return {pid: care._path(pid).read_bytes() for pid in order}

    before = snapshot()
    source = {pid: printer_observations._path(pid).read_bytes() for pid in order}
    target = store._path(REFUSED)
    marker = datastore_mode.seal_path(target.parent if shared else target)
    marker.write_text("sealed", encoding="utf-8")
    loop = scheduler()
    assert loop.tick() == 0
    assert "module maintenance refused: " + TASK in caplog.text
    assert loop._load()["tasks"][TASK]["attempted_at"] == START
    after = snapshot()
    assert after[REFUSED] == before[REFUSED]
    if shared:
        assert after == before
    else:
        assert care._read(OTHER)["meters"]["hours"]["at"] == START

    marker.unlink()
    elapsed = 1
    assert loop.tick() == 0 and snapshot() == after
    loop = scheduler()
    elapsed = 3599
    assert loop.tick() == 0 and snapshot() == after
    elapsed = 3600
    assert loop.tick() == 1
    assert loop._load()["tasks"][TASK]["attempted_at"] == START + elapsed
    for pid in order:
        meter = care._read(pid)["meters"]["hours"]
        # The hourly attempt retries refused samples without republishing an unchanged peer.
        already_sampled = pid == OTHER and not shared
        assert (meter["total"], meter["at"]) == (2, START if already_sampled else START + elapsed)
        if already_sampled:
            assert care._path(pid).read_bytes() == after[pid]
        assert printer_observations._path(pid).read_bytes() == source[pid]


@pytest.mark.parametrize("later_error", [False, True])
def test_first_refusal_survives_later_failure(monkeypatch, caplog, later_error):
    first = datastore_mode.DatastoreRefused("sealed_source", "private owner path")
    second = datastore_mode.DatastoreRefused("sealed_source", "private observation path")
    unrelated = RuntimeError("unrelated failure")
    order = printers(REFUSED, OTHER, "third-printer")
    monkeypatch.setattr(registry, "load", lambda: order)
    present = SimpleNamespace(exists=lambda: True)
    monkeypatch.setattr(care, "_guarded_path", Mock(side_effect=[first, present, present]))
    refresh = Mock(side_effect=[None, unrelated if later_error else second])
    monkeypatch.setattr(care, "refresh", refresh)

    with pytest.raises(RuntimeError if later_error else datastore_mode.DatastoreRefused) as caught:
        care.due_check()
    assert caught.value is (unrelated if later_error else first)
    assert [call.args[0] for call in refresh.call_args_list] == [OTHER, "third-printer"]
    messages = [row.getMessage() for row in caplog.records if row.name == care.__name__]
    expected = [REFUSED] if later_error else [REFUSED, "third-printer"]
    assert len(messages) == len(expected)
    for pid, message in zip(expected, messages):
        assert hashlib.sha256(pid.encode()).hexdigest()[:12] in message
        assert "sealed_source" in message
        assert pid not in message and "private" not in message


def test_registry_failure_propagates(monkeypatch):
    error = datastore_mode.DatastoreRefused("sealed_source")
    monkeypatch.setattr(registry, "load", Mock(side_effect=error))
    refresh = Mock()
    monkeypatch.setattr(care, "refresh", refresh)
    with pytest.raises(datastore_mode.DatastoreRefused) as caught:
        care.due_check()
    assert caught.value is error
    refresh.assert_not_called()


def test_unconfigured_and_missing_printers_are_skipped(monkeypatch):
    records = printers("disabled", "missing", OTHER)
    records["disabled"].configured = False
    monkeypatch.setattr(registry, "load", lambda: records)
    guard = Mock(side_effect=[SimpleNamespace(exists=lambda: False), SimpleNamespace(exists=lambda: True)])
    monkeypatch.setattr(care, "_guarded_path", guard)
    refresh = Mock()
    monkeypatch.setattr(care, "refresh", refresh)
    care.due_check()
    assert [call.args[0] for call in guard.call_args_list] == ["missing", OTHER]
    refresh.assert_called_once()
    assert refresh.call_args.args[0] == OTHER
