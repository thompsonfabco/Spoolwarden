"""RTA-X0025: the held-reservation reconciliation tick pages through every held reservation."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from spoolwarden.enterprise.store.repos import production_assignment
from spoolwarden.plugins.print_management import assignment_reconcile


def test_x0025_a_full_page_is_followed_by_the_next_page_and_then_a_restart(monkeypatch):
    ids = sorted(str(uuid4()) for _ in range(120))  # held reservations in id order
    asked = []  # the `after` value of each read

    def page(_tx, limit=50, after=None):
        asked.append(after)
        rows = [i for i in ids if after is None or i > after][:limit]
        return {"outcome": "ok", "items": [
            {"reservation_id": i, "attempt_id": str(uuid4()), "authority_id": "a", "authority_generation": 1,
             "spool_id": "1", "registration_marker": "m"} for i in rows]}

    class _Ctx:
        def __enter__(self):
            return SimpleNamespace()

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(assignment_reconcile, "_held_cursor", None, raising=False)
    monkeypatch.setattr(assignment_reconcile.demo, "is_on", lambda: False)
    monkeypatch.setattr(assignment_reconcile.service, "require_capability", lambda *_a, **_k: {})
    monkeypatch.setattr(assignment_reconcile.store, "get", lambda *_a: SimpleNamespace(write=SimpleNamespace(task=lambda _n: _Ctx())))
    monkeypatch.setattr(assignment_reconcile, "_fetch_inventory_snapshot", lambda _cfg: (None, {}))
    monkeypatch.setattr(assignment_reconcile, "expire_prestart_reservations", lambda _tx: {"outcome": "ok"})
    monkeypatch.setattr(production_assignment, "active_held_reservations", page)
    for _ in range(4):
        assignment_reconcile.reconcile_tick()
    assert asked == [None, ids[49], ids[99], None]
