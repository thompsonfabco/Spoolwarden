"""Never wider on the bound restore (T08-2, D548)."""
from __future__ import annotations

from spoolwarden.enterprise.store.restore import bound_live, live_state, models


def test_only_disaster_skips_reading_the_live_accounts(monkeypatch, tmp_path):
    calls: list[str] = []      # which reading of the live state was made
    monkeypatch.setattr(models, "_build_conninfo_for_role", lambda role: (f"dbname={role}", {}, role))
    monkeypatch.setattr(live_state, "_capture_live_state", lambda conninfo, path: calls.append("live"))
    monkeypatch.setattr(live_state, "_write_disaster_live_state", lambda path, conninfo: calls.append("disaster"))
    monkeypatch.setattr(live_state, "_read_live_state", lambda path: {"mode": calls[-1]})
    bound_live.capture(tmp_path)
    bound_live.capture(tmp_path, disaster=True)
    assert calls == ["live", "disaster"]
