"""RTA-X0124: `GET /api/health` says when the current checks could not be read (a row to look at), instead of an empty
list that reads as "nothing to look at"."""
from __future__ import annotations

from spoolwarden import health, status
from spoolwarden.api import middleware


class _NoEvents:
    """An event store with nothing in it (health_view reads past health events from it)."""

    def read(self, since=0, limit=None, **kw):
        return {"events": []}

    def all_events(self, kinds=()):
        return []

    def __getattr__(self, name):
        return lambda *a, **k: []


def test_x0124_checks_that_cannot_be_read_are_a_row_to_look_at(monkeypatch):
    def broken(cfg):
        raise RuntimeError("status broke")
    monkeypatch.setattr(status, "collect", broken)
    rows = middleware._current_checks()
    assert len(rows) == 1 and rows[0]["state"] == "look" and rows[0]["key"] and rows[0]["group"] == "Hub"
    view = health.health_view(current_checks=rows, store=_NoEvents())
    assert [c["now"] for c in view["checks"]] == ["look"]
