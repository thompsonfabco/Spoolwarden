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


def test_the_reader_counter_takes_the_higher_number_and_the_gap():
    calls: list[tuple[str, object]] = []      # SQL statements and parameters issued against scratch

    class _Cur:
        def execute(self, sql, params=None):
            calls.append((sql, params))

        def fetchone(self):
            return (3,)      # the restored database's next number

    bound_live.raise_reader_counter(_Cur(), 9, 1000)
    assert calls[-1][1] == (1009,) and "INSERT INTO devices.reader_token_counter" in calls[-1][0]
