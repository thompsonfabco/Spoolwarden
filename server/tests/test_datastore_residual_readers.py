"""Refusals stay actionable at the reader, report and production boundaries."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm, hardware_readers, watch
from spoolwarden.inventory_client import InventoryError
from spoolwarden.plugins.print_management import external_runs as ingest
from spoolwarden.setup_console import printer_live_tab
from test_hub_printer_live import SERIAL, env, get, helper, post, stub  # noqa: F401


@pytest.fixture
def blocked():
    return dm.DatastoreRefused("sealed_source", "/private/reader")


def test_hardware_refusal_does_not_skip_independent_reader(monkeypatch, blocked):
    monkeypatch.setattr(hardware_readers.demo, "is_on", lambda: False)
    readers = {n: hardware_readers.HardwareReader(n, "metric", lambda: [("source", 1)]) for n in ("a", "b")}
    history = Mock()
    history.record_many.side_effect = [blocked, 1]
    with pytest.raises(dm.DatastoreRefused) as exc:
        hardware_readers.poll(readers, history)
    assert exc.value is blocked and history.record_many.call_count == 2


@pytest.mark.parametrize("family", ["bambu", "klipper"])
def test_report_refusal_logged_once_without_traceback(family, blocked, caplog):
    watcher = watch.Watcher(sink=Mock())
    watcher._klipper = Mock()
    watcher._klipper.live.return_value = {"state": "connected", "print": "printing"}
    watcher._step = Mock(side_effect=[blocked, blocked, None])
    for _ in range(3):
        if family == "bambu":
            watcher.on_report("pid", {"gcode_state": "RUNNING"}, False)
        else:
            watcher.on_klipper("pid", "status", {})
    assert watcher._step.call_count == 3 and not watcher._paused
    records = [r for r in caplog.records if r.name == "spoolwarden.watch" and blocked.reason in r.getMessage()]
    assert len(records) == 1 and not records[0].exc_info and blocked.action in records[0].getMessage()
    assert blocked.detail not in caplog.text


@pytest.mark.parametrize("where", ["read", "write"])
def test_pause_waits_for_store_recovery(where, blocked):
    watcher = watch.Watcher(sink=Mock())
    p = watcher._p["pid"] = watch._Printer()
    p.state, p.pending = "PAUSE", True
    watcher._run = Mock(return_value="run")
    watcher._write = Mock(side_effect=[blocked, None] if where == "write" else None)
    obs = {"state": "PAUSE", "percent": 50, "job": "job", "runout": True}
    reader = Mock(side_effect=[blocked, obs] if where == "read" else [obs, obs])
    assert not watcher._decide("pid", True, reader=reader)
    assert p.pending
    assert watcher._decide("pid", True, reader=reader)
    assert not p.pending and not watcher._paused


@pytest.mark.parametrize("where", ["summary", "light", "usage"])
def test_live_refusals_reach_setup_guard(stub, monkeypatch, blocked, where):  # noqa: F811
    if where == "usage":
        error = InventoryError("private", 503, dm.refusal_fields(blocked))
        monkeypatch.setattr(printer_live_tab.usage, "undo", Mock(side_effect=error))
        response = post(stub.c, "usage/e1/undo")
    else:
        if where == "summary":
            monkeypatch.setattr(stub.printers, "summary", Mock(side_effect=blocked))
        else:
            monkeypatch.setattr(stub.printers.klipper, "model", Mock(side_effect=blocked))
        response = get(stub.c, f"printers/{SERIAL if where == 'summary' else stub.k}/live")
    assert response.status_code == 503
    assert dm.refusal_fields(blocked).items() <= response.json().items()
    assert blocked.detail not in response.text


def test_usage_refusal_retains_offset_and_allows_next_printer(monkeypatch, blocked):
    cfg = {"modules": {"print_management": True}}
    monkeypatch.setattr(ingest.config, "load", lambda: cfg)
    monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **k: cfg)
    writer = SimpleNamespace(task=lambda task: nullcontext(task))
    monkeypatch.setattr(ingest.store, "get", lambda: SimpleNamespace(write=writer))
    monkeypatch.setattr(ingest.production_runs, "publish_health", Mock())
    monkeypatch.setattr(ingest.production_runs, "targets", lambda *a: [("a", 1, "e"), ("b", 1, "e")])
    monkeypatch.setattr(ingest.production_gateway_status, "enrollments", lambda tx, ids: {i: (3, 0) for i in ids})
    record = Mock()
    monkeypatch.setattr(ingest.production_runs, "record", record)
    monkeypatch.setattr(ingest, "_references", Mock(side_effect=[blocked, ([], 0)]))
    sample = SimpleNamespace(connectivity="online", family="bambu")
    runs = ingest.ExternalRuns(SimpleNamespace(observe=Mock(return_value=sample)))
    runs.offsets["a"] = 42
    with pytest.raises(dm.DatastoreRefused) as exc:
        runs.tick()
    assert exc.value is blocked and runs.offsets["a"] == 42
    assert record.call_count == 1 and record.call_args.args[1] == "b"

def test_refused_start_retries_without_replaying_success(monkeypatch, blocked):
    sink = Mock()
    sink.is_raised.return_value = False
    watcher = watch.Watcher(sink=sink)
    monkeypatch.setattr(watch.registry, "load", lambda: {})
    monkeypatch.setattr(watch.event_sink, "runs", Mock())
    watcher.on_report("pid", {"gcode_state": "IDLE"}, True)
    sink.write.side_effect = [blocked, None]
    report = {"gcode_state": "RUNNING", "subtask_name": "job"}
    watcher.on_report("pid", report, False)
    assert watcher._p["pid"].state == "IDLE"
    watcher._errors = Mock(side_effect=[blocked, None])
    watcher.on_report("pid", report, False)
    watcher.on_report("pid", report, False)
    assert watcher._p["pid"].state == "RUNNING"
    assert [call.args[0] for call in sink.write.call_args_list] == ["print.started", "print.started"]


def test_final_pause_refusal_retries_on_next_ambiguous_report(monkeypatch, blocked):
    sink = Mock()
    sink.is_raised.return_value = False
    watcher = watch.Watcher(sink=sink)
    monkeypatch.setattr(watch.registry, "load", lambda: {})
    monkeypatch.setattr(watch.event_sink, "runs", Mock())
    timer = Mock()
    monkeypatch.setattr(watch.threading, "Timer", timer)
    watcher.on_report("pid", {"gcode_state": "RUNNING"}, True)
    report = {"gcode_state": "PAUSE"}
    watcher._bambu = Mock()
    watcher._bambu.wait_report.return_value = report
    watcher.on_report("pid", report, False)
    sink.write.side_effect = [blocked, None]
    _, callback, args = timer.call_args.args
    callback(*args)
    assert watcher._p["pid"].pending
    watcher.on_report("pid", report, False)
    watcher.on_report("pid", report, False)
    assert not watcher._p["pid"].pending
    assert [call.args[0] for call in sink.write.call_args_list] == ["print.paused", "print.paused"]
