"""RTA-X0009 rework 1 (review findings 1 and 5), on PostgreSQL:
- a save refused for a stale form leaves its `enterprise.policy_changed` (state refused) row in the audit log; it was
  queued in the write transaction the refusal rolled back;
- two saves on one version, from two root processes on a Hub with no active built-in administrator: exactly one
  wins and the other gets 409 `policy_changed` (every policy save takes one transaction-level advisory lock before it
  reads the version it builds on)."""
from __future__ import annotations

import threading

from test_enterprise_helper_pg import _call, CODE, pg_helper_env  # noqa: F401

from spoolwarden.helper import ops_enterprise_policy, tx as helper_tx


def _version(pg_store) -> int:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._repos().policy.current(rtx).version


def _one(pg_role_conn, sql: str):
    with pg_role_conn("postgres", autocommit=True) as su:
        with su.cursor() as cur:
            cur.execute(sql)
            return cur.fetchone()[0]


# the audit rows of refused policy saves (state refused in the values)
REFUSED_ROWS = ("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.policy_changed' "
                "AND 'refused' = ANY(value_values)")


def test_x0009_r1_a_stale_save_leaves_its_refused_audit_row(pg_helper_env, pg_role_conn):
    opened = _version(pg_helper_env)
    assert _call("enterprise_policy_set", code=CODE, sessions={"client_abs_s": 1234})["ok"] is True
    before = _one(pg_role_conn, REFUSED_ROWS)
    r = _call("enterprise_policy_set", code=CODE, policy_version=opened, password={"history_count": 7})
    assert r["ok"] is False and r["status"] == 409 and r["code"] == "policy_changed", r
    assert _one(pg_role_conn, REFUSED_ROWS) == before + 1


def test_x0009_r1_two_saves_on_one_version_without_a_builtin_admin(pg_helper_env, pg_role_conn):
    """Another writer (as a CLI save: its own connection, append_version) has stored a version on top of the one
    the form opened and not committed yet. The form's save must wait for it and then be refused, not compare
    against the version it cannot see yet and store over it."""
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.store import pool
    assert _one(pg_role_conn, "SELECT count(*) FROM identity.app_user WHERE active AND role_id = 'administrator'") == 0
    opened = _version(pg_helper_env)
    got: dict = {}

    def form_save():
        try:
            got["form"] = _call("enterprise_policy_set", code=CODE, policy_version=opened,
                                password={"history_count": 7})
        except Exception as e:  # noqa: BLE001 - an error is a result here (the save must not pass)
            got["form"] = {"ok": False, "status": None, "error": repr(e)}

    other = policy._normalize_policy(policy.DEFAULTS)
    other["toggles"]["admins_local_only"] = False
    other["sessions"]["client_abs_s"] = 1234
    form = threading.Thread(target=form_save, name="form")
    cli = pool.open_store("helper", config=pg_helper_env["helper"].config)   # a second root process (the CLI)
    try:
        with cli.write.helper() as tx:
            written = ops_enterprise_policy._pg_save_policy(tx, other, actor_type="cli", actor_id="t", actor_name="t",
                                                            reason="other writer")
            form.start()
            form.join(1.5)                   # the form's save waits on the other writer's lock (or, unlocked, runs on)
    finally:
        cli.close()
        if form.ident is not None:
            form.join(30)
    assert got["form"]["status"] == 409 and got["form"].get("code") == "policy_changed", got
    assert _version(pg_helper_env) == written                                   # the other writer won
    assert _one(pg_role_conn, f"SELECT count(*) FROM policy.document WHERE version > {int(opened)}") == 1   # only it
