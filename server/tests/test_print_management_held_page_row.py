"""RTA-X0025: held reservations are read a page at a time (migration 0034)."""
from __future__ import annotations

from spoolwarden import config
from spoolwarden.enterprise.store.repos import production_assignment, production_reservations as repo
from spoolwarden.plugins.print_management import admission_anchor, reservations
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_reservations import _ready_assignment
from test_print_management_uploads import uploads  # noqa: F401  Mounted activation and verified enterprise sessions.


def _claim(owner, pg_store, monkeypatch, name):
    """One user's admitted claim on the shared fixture spool; returns the held reservation id."""
    writer = pg_store["service"].write
    uid, token = _session(owner, name)
    plate, body, _ = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=1000)
    args = (plate, body["printer_id"], body["qualification_id"], body["approval_id"], body["attempt_id"], 1)
    with writer.user(token, expected_user_id=uid) as (tx, _):
        plan = repo.plan(tx, *args)
    sources = reservations.refresh(plan, config.load(), writer)
    with writer.user(token, expected_user_id=uid) as (tx, _):
        assert repo.assign(tx, *args, plan, admission_anchor.read(), sources)["outcome"] == "ok"
    return owner.execute("SELECT reservation_id FROM production.material_reservation WHERE attempt_id = %s",
                         (body["attempt_id"],)).fetchone()[0]


def test_x0025_held_reservations_are_read_a_page_at_a_time(uploads, pg_store, monkeypatch):  # noqa: F811
    _, owner, *_ = uploads
    ids = sorted(str(_claim(owner, pg_store, monkeypatch, name)) for name in ("x25-east", "x25-west"))
    with pg_store["service"].write.task("production_cost_capture") as tx:
        first = production_assignment.active_held_reservations(tx, limit=1)
        assert [item["reservation_id"] for item in first["items"]] == ids[:1]
        second = production_assignment.active_held_reservations(tx, limit=1, after=ids[0])
        assert [item["reservation_id"] for item in second["items"]] == ids[1:]
        assert production_assignment.active_held_reservations(tx, limit=1, after=ids[1])["items"] == []
        both = production_assignment.active_held_reservations(tx, limit=50)
        assert [item["reservation_id"] for item in both["items"]] == ids
