"""Durable operational framework state and explicit authorization boundaries."""
from types import SimpleNamespace

import pytest
from spoolwarden import demo, operational_state, rules, telemetry
from spoolwarden.rule_journal import RuleJournal
from spoolwarden.telemetry_history import TelemetryHistory


@pytest.fixture
def state_io(monkeypatch):
    # Exercise the journal/history logic with a local test state directory.
    import json
    monkeypatch.setattr(operational_state, "write", lambda path, value: path.write_text(json.dumps(value)))
    monkeypatch.setattr(operational_state, "read",
                        lambda path, default: json.loads(path.read_text()) if path.exists() else default)
    monkeypatch.setattr(demo, "is_on", lambda: False)


def test_history_reopen_and_capacity(tmp_path, state_io):
    reg = telemetry.build_registry((telemetry.MetricSpec("rh", "%", 0, 100),))
    path = tmp_path / "history.json"
    history = TelemetryHistory(reg, path=path, capacity=2)
    history.record_many([("rh", "a", 10), ("rh", "b", 20), ("rh", "a", 30)])
    reopened = TelemetryHistory(reg, path=path, capacity=2)
    assert [s.value for s in reopened.read("rh")] == [20, 30]
    assert [s.value for s in reopened.read("rh", source="a")] == [30]
    with pytest.raises(ValueError):
        reopened.record("rh", "a", 101)


def test_history_pages_survive_interrupted_append_and_trim(tmp_path, monkeypatch, state_io):
    import time
    from spoolwarden import telemetry_pages

    reg = telemetry.build_registry((telemetry.MetricSpec("n", "g"),))
    path = tmp_path / "history.json"
    now = time.time()
    operational_state.write(path, {"version": 1, "samples": [
        {"metric": "n", "source": "station", "at": now, "value": i} for i in range(500)]})
    history = TelemetryHistory(reg, path=path, capacity=513)
    history.record("n", "station", 500)
    original = operational_state.write

    def interrupt(target, value):
        if target == path:
            raise OSError("index write failed")
        original(target, value)

    batch = [("n", "station", i) for i in range(501, 1001)]
    with monkeypatch.context() as patch:
        patch.setattr(operational_state, "write", interrupt)
        with pytest.raises(OSError):
            history.record_many(batch)
    reopened = TelemetryHistory(reg, path=path, capacity=513)
    assert [s.value for s in reopened.read("n")] == list(range(501))
    monkeypatch.setattr(telemetry_pages.safe_fs, "unlink", lambda p, missing_ok: p.unlink(missing_ok=missing_ok))
    reopened.record_many(batch)
    assert [s.value for s in reopened.read("n")] == list(range(488, 1001))
    reopened.prune()
    assert [s.value for s in reopened.read("n")] == list(range(488, 1001))


def test_history_hot_append_does_not_read_sealed_pages(tmp_path, state_io, monkeypatch):
    reg = telemetry.build_registry((telemetry.MetricSpec("n", "g"),))
    path = tmp_path / "history.json"
    history = TelemetryHistory(reg, path=path)
    history.record_many([("n", "station", i) for i in range(900)])
    original = operational_state.read
    def read_index_only(target, default):
        assert target == path
        return original(target, default)
    monkeypatch.setattr(operational_state, "read", read_index_only)
    history.record("n", "station", 900)


def test_recent_reads_stop_at_matching_page_and_respect_global_capacity(tmp_path, monkeypatch, state_io):
    from spoolwarden import telemetry_pages

    path = tmp_path / "history.json"
    reg = telemetry.build_registry((telemetry.MetricSpec("n", "g"),))
    history = TelemetryHistory(reg, path=path)
    history.record_many([("n", "odd" if i % 2 else "even", i) for i in range(770)])
    pages_read = []
    read_page = telemetry_pages.read_page

    def counted(path, ref):
        pages_read.append(ref[0])
        return read_page(path, ref)

    monkeypatch.setattr(telemetry_pages, "read_page", counted)
    assert [s.value for s in history.read("n", limit=1)] == [769]
    assert pages_read == []
    assert [s.value for s in history.read("n", source="odd", limit=3)] == [765, 767, 769]
    assert len(pages_read) == 1
    reopened = TelemetryHistory(reg, path=path, capacity=4)
    assert [s.value for s in reopened.read("n", source="even")] == [766, 768]
    assert len(pages_read) == 2


def test_history_syncs_new_page_before_publishing_index(tmp_path, state_io, monkeypatch):
    from spoolwarden import telemetry_pages

    path = tmp_path / "history.json"
    history = TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec("n", "g"),)), path=path)
    history.record("n", "station", 1)
    def fail_sync(folder):
        raise OSError("directory sync failed")
    monkeypatch.setattr(telemetry_pages.safe_fs, "fsync_dir", fail_sync)
    with pytest.raises(OSError, match="directory sync"):
        history.record_many([("n", "station", 2)] * 256)
    assert [sample.value for sample in history.read("n")] == [1]


@pytest.mark.parametrize("phase,expected_end", [("before_index", 300), ("after_commit", 600)])
def test_history_reopens_after_writer_process_exit(phase, expected_end):
    import os
    from pathlib import Path
    import subprocess
    import sys
    from spoolwarden import config

    path = config.paths().state / "history.json"
    reg = telemetry.build_registry((telemetry.MetricSpec("sequence", "count"),))
    history = TelemetryHistory(reg, path=path, capacity=400)
    history.record_many([("sequence", "fixture", i) for i in range(300)])
    writer = """
import os
from pathlib import Path
import sys
from spoolwarden import operational_state, telemetry
from spoolwarden.telemetry_history import TelemetryHistory
path, phase = Path(sys.argv[1]), sys.argv[2]
real_write = operational_state.write
def write(target, value):
    if phase == "before_index" and target == path:
        os._exit(37)
    real_write(target, value)
operational_state.write = write
reg = telemetry.build_registry((telemetry.MetricSpec("sequence", "count"),))
TelemetryHistory(reg, path=path, capacity=400).record_many([("sequence", "fixture", i) for i in range(300, 600)])
os._exit(38)
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[1]),
                                                      os.environ.get("PYTHONPATH", "")]))
    process = subprocess.run([sys.executable, "-c", writer, str(path), phase], env=env, timeout=60)
    assert process.returncode == (37 if phase == "before_index" else 38)
    reopened = TelemetryHistory(reg, path=path, capacity=400)
    assert [s.value for s in reopened.read("sequence")] == list(range(max(0, expected_end - 400), expected_end))
    reopened.record_many([("sequence", "fixture", i) for i in range(expected_end, expected_end + 300)])
    assert [s.value for s in reopened.read("sequence")] == list(range(expected_end - 100, expected_end + 300))


@pytest.mark.parametrize("change", [None, "disable", "replace_event"])
def test_rule_journal_claim_and_no_replay(tmp_path, monkeypatch, state_io, change):
    actions = rules.build_registry((rules.ActionSpec("print.notify", ("channel",)),))
    monkeypatch.setattr(rules, "configured_registry", lambda cfg: actions)
    cfg = {"operational_rules": [{"key": "failure", "trigger": "print.failed", "action": "print.notify",
                                 "arguments": {"channel": "ops"}, "enabled": True}]}
    class Store:
        head = 1
        kind = "print.failed"
        def last_id(self):
            return self.head
        def oldest(self):
            return 1
        def read(self, cursor, limit):
            return {"next": self.head, "events": [{"id": 2, "kind": "print.failed"}] if cursor < 2 <= self.head else []}
        def get(self, eid):
            return {"id": 2, "kind": self.kind} if eid == 2 and self.head >= 2 else None
    store = Store()
    journal = RuleJournal(path=tmp_path / "rules.json", store=store, config_loader=lambda: cfg)
    assert journal.poll() == 0
    store.head = 2
    assert journal.poll() == 1
    assert journal.poll() == 0
    seen = []
    def audit(intent, status):
        seen.append(status)
        if status == "claimed":
            if change == "disable":
                cfg["operational_rules"][0]["enabled"] = False
            elif change == "replace_event":
                store.kind = "print.finished"

    executed = journal.execute_one(authorize=lambda intent: True, execute=lambda intent: seen.append(intent.event_id),
                                   audit=audit)
    assert executed is (change is None)
    assert seen == (["claimed", 2, "completed"] if executed else ["claimed", "uncertain"])
    assert not journal.execute_one(authorize=lambda intent: True, execute=lambda intent: pytest.fail("replay"),
                                   audit=lambda *args: None)


def test_state_snapshot_rejects_oversize_and_uses_private_mode(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(operational_state.safe_fs, "read_bytes", lambda path, max_bytes: b"x" * max_bytes)
    with pytest.raises(ValueError, match="size limit"):
        operational_state.read(tmp_path / "state.json", {})
    monkeypatch.setattr(operational_state.pairing, "make_state_dir", lambda path: None)
    monkeypatch.setattr(operational_state.pairing, "_write_atomic",
                        lambda path, raw, mode, state_owned: seen.append((mode, state_owned)))
    operational_state.write(tmp_path / "state.json", {"version": 1})
    assert seen == [(0o600, True)]


def test_monthly_history_only_exposes_approved_global_metrics(tmp_path, state_io):
    from datetime import datetime, timezone

    reg = telemetry.build_registry((
        telemetry.MetricSpec("environment.rh", "%", 0, 100, analytics=True),
        telemetry.MetricSpec("private.metric", "W"),
    ))
    history = TelemetryHistory(reg, path=tmp_path / "history.json")
    history.record_many([("environment.rh", "private-source-a", 20),
                         ("environment.rh", "private-source-b", 40),
                         ("private.metric", "private-source-a", 100)])
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    got = history.monthly(("2000-01", month))
    assert set(got) == {"environment.rh"}
    assert got["environment.rh"]["series"] == [
        {"month": "2000-01", "value": None, "minimum": None, "maximum": None, "samples": 0},
        {"month": month, "value": 30, "minimum": 20, "maximum": 40, "samples": 2},
    ]
    assert "private-source" not in str(got)
    assert history.monthly((month,), printer="P1")["environment.rh"]["series"][0]["value"] is None


def test_claim_rejects_changed_or_missing_event(tmp_path, monkeypatch, state_io):
    actions = rules.build_registry((rules.ActionSpec("print.notify"),))
    monkeypatch.setattr(rules, "configured_registry", lambda cfg: actions)
    cfg = {"operational_rules": [{"key": "failure", "trigger": "print.failed",
                                  "action": "print.notify", "enabled": True}]}
    store = SimpleNamespace(last_id=lambda: 2, oldest=lambda: 1,
                            read=lambda cursor, limit: {"next": 2, "events": [{"id": 2, "kind": "print.failed"}]},
                            get=lambda eid: {"id": eid, "kind": "print.finished"})
    path = tmp_path / "rules.json"
    operational_state.write(path, {"version": 1, "cursor": 1, "pending": []})
    journal = RuleJournal(path=path, store=store, config_loader=lambda: cfg)
    assert journal.poll() == 1
    assert not journal.execute_one(authorize=lambda intent: True,
                                   execute=lambda intent: pytest.fail("changed event executed"),
                                   audit=lambda *args: None)


def test_rule_reconciliation_requires_acknowledged_audit(tmp_path, state_io):
    path = tmp_path / "rules.json"
    store = SimpleNamespace(last_id=lambda: 4)
    journal = RuleJournal(path=path, store=store)
    operational_state.write(path, {"version": 1, "cursor": 4, "pending": [
        {"rule": "failure", "action": "print.notify", "event_id": 4, "status": "claimed",
         "arguments": [["channel", "private"]]}]})
    assert "private" not in str(journal.overview())
    assert not journal.reconcile("failure", 4, authorize=lambda i: True, audit=lambda *a: False)
    assert journal.reconcile("failure", 4, authorize=lambda i: True, audit=lambda *a: True)
    assert journal.overview()["pending"] == []
