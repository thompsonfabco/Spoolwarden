"""Server wave 1, auth group: an operator task may only name a work order that belongs to its own owner and
project (RTA-X0035). Runs on PostgreSQL through the Stage 5 fixtures."""
from __future__ import annotations

from uuid import uuid4

from test_print_management_stage5_automation_work_orders import (  # noqa: F401  (pg fixtures of that module)
    _pg_login,
    _pg_seed_automated_attempt,
    _pg_setup_env,
)

from spoolwarden.enterprise.store.repos import production_shift_tasks


def _work_order(owner, owner_id: str, project_key: str = "") -> str:
    """Insert a work order for `owner_id` and return its id."""
    return str(owner.execute(
        "INSERT INTO production.work_order(owner_id, project_key, title, requested_quantity) "
        "VALUES (%s, %s, 'order', 1) RETURNING work_order_id", (owner_id, project_key)).fetchone()[0])


def test_x0035_operator_task_parents_must_share_the_tasks_owner(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Own work order accepted; another owner's, and an id that does not exist, answer not_found and add no row."""
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "s1-task-admin", "administrator", aal=2)
    seeded = _pg_seed_automated_attempt(owner, pg_store, admin_id, pool_id="pool-s1-task", initial_phase="running")
    printer_owner, printer_project = owner.execute(
        "SELECT owner_id, coalesce(project_id, '') FROM production.printer_profile WHERE printer_id=%s",
        (seeded["printer_id"],)).fetchone()
    mine = _work_order(owner, printer_owner, printer_project)
    foreign = _work_order(owner, "someone-else")

    def create(**parents):
        with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
            return production_shift_tasks.create_task(tx, task_kind="shift_handoff", printer_id=seeded["printer_id"],
                                                      **parents)

    assert create(work_order_id=mine)["outcome"] == "ok"
    assert create(work_order_id=foreign)["outcome"] == "not_found"
    assert create(work_order_id=uuid4())["outcome"] == "not_found"
    assert create(plate_id=uuid4())["outcome"] == "not_found"
    assert owner.execute("SELECT count(*) FROM production.operator_task WHERE work_order_id=%s",
                         (foreign,)).fetchone() == (0,)
