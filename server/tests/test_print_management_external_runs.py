"""Run the released watcher entry with isolated observation and usage sources."""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from spoolwarden import watch
from spoolwarden.plugins.print_management import external_runs as ingest
from test_print_management_fleet import enabled  # noqa: F401
from test_x0296_live_targets import CASES, START, Feed


def test_watch_poll_observes_only_when_enabled(monkeypatch):
    cfg = {"modules": {"print_management": True}}
    calls = []
    snapshots = []
    sample = SimpleNamespace(family="bambu", connectivity="online")
    fleet = SimpleNamespace(observe=lambda pid, generation: calls.append((pid, generation)) or sample)
    watcher = watch.Watcher(sink=SimpleNamespace(conditions=lambda: [])).attach(
        providers=SimpleNamespace(production_fleet=fleet))
    monkeypatch.setattr(watch.registry, "load", lambda: {})
    monkeypatch.setattr(ingest.config, "load", lambda: cfg)
    monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **k: cfg)
    writer = SimpleNamespace(task=lambda task: nullcontext(task))
    monkeypatch.setattr(ingest.store, "get", lambda: SimpleNamespace(write=writer))
    monkeypatch.setattr(ingest.production_runs, "targets", lambda tx, after: [("printer", 8, "epoch")])
    monkeypatch.setattr(ingest.production_runs, "publish_health", lambda tx, draining: None)
    monkeypatch.setattr(ingest.production_gateway_status, "enrollments", lambda tx, ids: {"printer": (3, 0)})
    monkeypatch.setattr(ingest.production_runs, "record", lambda *args: snapshots.append(args))
    monkeypatch.setattr(ingest.usage, "entries", lambda pid, days, evidence: [
        {"id": "open", "print_id": "source-run", "at": "2026-01-01T00:00:01Z", "error": "deduction_uncertain"},
        {"id": "unsaved", "print_id": "source-run", "at": "2026-01-01T00:00:01Z", "error": "settlement_unsaved"},
        {"id": "src", "print_id": "source-run", "at": "2026-01-01T00:00:00Z",
         "job": "secret.3mf", "spool_id": 28, "grams": 56}])
    watcher.poll()
    watcher.poll()
    cfg["modules"]["print_management"] = "false"
    watcher.poll()
    cfg["modules"]["print_management"] = True
    watcher.poll()
    assert calls == [("printer", 8)] * 3
    first, repeated, reenabled = snapshots
    assert first == repeated
    assert first[:3] == ("production_ingest", "printer", "epoch")
    assert first[3] != reenabled[3]
    assert first[4:] == (sample, [{"id": "src", "at": 1767225600.0, "run": "source-run"}], 3)


def test_usage_reader_batches_and_filters_invalid_evidence(monkeypatch):
    rows = [{"id": str(i), "ended": 1700000000 + i, "job": str(i // 2)} for i in range(150)]
    rows.extend([{"id": "bad", "ended": float("nan")}, {"id": 11, "ended": 5}])
    monkeypatch.setattr(ingest.klipper_usage, "entries", lambda pid, days, evidence: rows[::-1])
    first, cursor = ingest._references("klipper", "pid", 0)
    last, following = ingest._references("klipper", "pid", cursor)
    assert cursor == 128 and following == 0
    assert [ref["id"] for ref in first + last] == [str(i) for i in range(150)]
    assert (first + last)[-1]["run"] == "74"
    assert ingest._references("prusa", "pid", 0) == ([], 0)


def test_a_report_that_may_be_a_repeat_is_no_run_of_its_own(monkeypatch):
    at = "2026-01-01T00:00:00Z"
    rows = [{"id": "repeat", "at": at, "error": "print_repeated"},
            {"id": "in trouble", "at": at, "error": "printer_unreachable", "why": "print_repeated"},
            {"id": "first", "at": at, "error": "printer_unreachable"}]
    monkeypatch.setattr(ingest.usage, "entries", lambda pid, days, evidence: rows)
    assert [ref["id"] for ref in ingest._references("bambu", "printer", 0)[0]] == ["first"]


PRINT = "a" * 32  # the print id of the entries below


@pytest.mark.parametrize("answer", [None, "taken", "printed again", "printed again, then undone"])
def test_a_repeat_with_a_spool_in_one_slot_only_is_a_run_only_when_it_was_printed_again(monkeypatch, answer):
    """The slot without a spool has an entry with neither error nor why; the other one waits for the owner, or has the answer."""
    at = "2026-01-01T00:00:00Z"
    asked = {"id": "asked", "print_id": PRINT, "at": at, "spool_id": 7, "grams": 21.92,
             **{None: {"error": "deduction_uncertain", "attempt": 0, "why": "print_repeated"}, "taken": {"error": "print_repeated"},
                "printed again": {}, "printed again, then undone": {"undone": True}}[answer]}
    rows = [asked, {"id": "empty slot", "print_id": PRINT, "at": at, "spool_id": None, "grams": 9.6}]
    monkeypatch.setattr(ingest.usage, "entries", lambda pid, days, evidence: rows)
    found = [ref["id"] for ref in ingest._references("bambu", "printer", 0)[0]]
    assert sorted(found) == ([] if answer in (None, "taken") else ["asked", "empty slot"])


@pytest.mark.parametrize("demo,enabled", [(True, True), (False, False)])
def test_disabled_or_demo_never_opens_store(monkeypatch, demo, enabled):
    monkeypatch.setattr(ingest.config, "load", lambda: {"modules": {"print_management": enabled}})
    monkeypatch.setattr(ingest.demo, "is_on", lambda: demo)
    monkeypatch.setattr(ingest.store, "get", lambda: pytest.fail("collector opened the store"))
    ingest.ExternalRuns(None).tick()


@pytest.mark.parametrize("source", sorted(CASES))
@pytest.mark.parametrize("enrolled,shift,counts", [
    (95, 0, True), (105, 0, False),
    (105, 3600, False),         # the clock was set forward after the enrollment: the report is still from before it
    (95, 3600, True),
    (3705, 3600, False), (95, -2, True), (105, -2, False),
])
def test_a_report_from_before_the_enrollment_never_counts(monkeypatch, enabled, source, enrolled, shift, counts):  # noqa: F811
    enrolled += START                   # the feed's dates start there
    feed = Feed(monkeypatch, source)
    feed.send(CASES[source][0])         # reported at 100
    feed.reader.observe("fixture", generation=1)
    feed.now, feed.shift = 106.0, float(shift)
    recorded, published, managed = [], [], []
    evidence = SimpleNamespace(**dict.fromkeys(
        ("observation_id", "attempt_id", "run", "state", "artifact_digest", "plate_id", "operation_id", "proof")))
    observe = feed.reader.observe
    monkeypatch.setattr(feed.reader, "observe", lambda pid, **kw: replace(observe(pid, generation=1), managed_evidence=evidence))
    monkeypatch.setattr(feed.reader.gateway, "publish", lambda *args: published.append(args))
    cfg = {"modules": {"print_management": True}}
    monkeypatch.setattr(ingest.config, "load", lambda: cfg)
    monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **k: {"modules": {
        "print_management": True, "printers": True, "klipper": True}})
    monkeypatch.setattr(ingest.service, "capability_enabled", lambda *a, **k: True)
    monkeypatch.setattr(ingest.store, "get", lambda: SimpleNamespace(write=SimpleNamespace(task=lambda task: nullcontext(task))))
    runs = ingest.production_runs
    monkeypatch.setattr(runs, "targets", lambda tx, after: [("fixture", 1, "epoch")])
    monkeypatch.setattr(runs, "publish_health", lambda tx, draining: None)
    monkeypatch.setattr(runs, "reviewed_stations", lambda tx, ids: {})

    def record(tx, pid, epoch, collector, sample, *rest, **kw):     # the database refuses a report from before the enrollment
        if sample.reported_at >= enrolled:
            recorded.append(sample)
    monkeypatch.setattr(runs, "record", record)
    monkeypatch.setattr(ingest.production_gateway_status, "enrollments", lambda tx, ids: {"fixture": (3, float(enrolled))})
    monkeypatch.setattr(ingest.production_jobs, "observe_attempt", lambda tx, **kw: managed.append(kw))
    monkeypatch.setattr(ingest, "_references", lambda *args: ([], 0))
    ingest.ExternalRuns(feed.reader).tick()
    assert (len(recorded), len(published), len(managed)) == (counts,) * 3
