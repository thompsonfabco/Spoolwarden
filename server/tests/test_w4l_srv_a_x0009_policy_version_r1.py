"""RTA-X0009 rework 1 (review finding 1), on PostgreSQL: a save refused for a stale form leaves its
`enterprise.policy_changed` (state refused) row in the audit log; it was queued in the write transaction the refusal
rolled back."""
from __future__ import annotations

from test_enterprise_helper_pg import _call, CODE, pg_helper_env  # noqa: F401

from spoolwarden.helper import tx as helper_tx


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
