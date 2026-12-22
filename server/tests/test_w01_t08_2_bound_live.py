"""Never wider and the admission of the bound restore (T08-2, D548)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.store.restore import bound_live, bound_run, live_state, models
from spoolwarden.enterprise.store.restore.journal import Refused


def test_only_disaster_skips_reading_the_live_accounts(monkeypatch, tmp_path):
    calls: list[str] = []      # which reading of the live state was made
    monkeypatch.setattr(models, "_build_conninfo_for_role", lambda role: (f"dbname={role}", {}, role))
    monkeypatch.setattr(live_state, "_capture_live_state", lambda conninfo, path: calls.append("live"))
    monkeypatch.setattr(live_state, "_write_disaster_live_state", lambda path, conninfo: calls.append("disaster"))
    monkeypatch.setattr(live_state, "_read_live_state", lambda path: {"mode": calls[-1]})
    bound_live.capture(tmp_path)
    bound_live.capture(tmp_path, disaster=True)
    assert calls == ["live", "disaster"]


def test_folders_an_earlier_restore_left_stop_the_bound_one(monkeypatch):
    def unresolved(*_args):
        raise bound_run.restore_flow.BackupError("unresolved restore folders")

    monkeypatch.setattr(bound_run.restore_flow, "_restore_slots", unresolved)
    with pytest.raises(Refused) as refused:
        bound_run._no_unresolved_folders()
    assert refused.value.code == "folders"


def test_a_running_drain_stops_the_bound_restore(monkeypatch):
    def busy():
        raise BlockingIOError("held")

    monkeypatch.setattr(bound_run.audit_spool, "restore_guard", busy)
    with pytest.raises(Refused) as refused, bound_run._drains_excluded():
        raise AssertionError("not reached")
    assert refused.value.code == "audit"


def test_a_host_that_admits_no_prints_gets_no_epoch(monkeypatch, tmp_path):
    monkeypatch.setattr(bound_live.config, "paths", lambda: SimpleNamespace(etc=tmp_path))
    bound_live.fence(None, "spool")      # no database is opened


def test_a_revocation_while_loading_stops_before_the_swap(monkeypatch, tmp_path):
    before = {"mode": "same_host", "devices": {"paired": [("d1", "h1")]}}      # the reading before the load
    monkeypatch.setattr(bound_live, "capture", lambda work_dir: {"mode": "same_host"})
    monkeypatch.setattr(bound_live, "read_devices", lambda connect, database: {"paired": []})
    with pytest.raises(Refused) as refused:
        bound_live.unchanged(tmp_path, before, None, "spool")
    assert refused.value.code == "changed"


def test_narrow_devices_upserts_reader_token_counter():
    calls: list[tuple[str, object]] = []      # SQL statements and parameters issued against scratch

    class _Cur:
        rowcount = 0      # fake deleted row count for narrow_devices

        def execute(self, sql, params=None):
            calls.append((sql, params))

    live = {
        "paired": [],
        "readers": [],
        "clients": [],
        "tokens": [],
        "bindings": [],
        "spent": [],
        "counter": [(5,)],
    }
    bound_live.narrow_devices(_Cur(), live)
    counter_calls = [(sql, params) for sql, params in calls if "reader_token_counter" in sql]
    assert len(counter_calls) == 1
    sql, params = counter_calls[0]
    assert "INSERT INTO devices.reader_token_counter (singleton, next_id) VALUES (true, %s)" in sql
    assert "ON CONFLICT (singleton) DO UPDATE" in sql
    assert "greatest(devices.reader_token_counter.next_id, EXCLUDED.next_id)" in sql
    assert params == (5,)
