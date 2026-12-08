"""Database test for the "active built-in administrator exists" predicate of ctx.public_policy (RC-5)."""

from __future__ import annotations

import hashlib

import pytest


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


@pytest.fixture
def su(pg_role_conn):
    """A superuser connection to the test database. Until the step_up.service_accounts_exempt column lands in
    0001_base.sql (it is another change's), it is added here with the same definition; the merged tree has it."""
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("ALTER TABLE policy.document "
                 "ADD COLUMN IF NOT EXISTS step_up_service_accounts_exempt boolean NOT NULL DEFAULT true")
    return conn


def _seed_policy(cur, **over) -> int:
    vals = {"manager_min_aal": 1, "auditor_min_aal": 1, "admin_min_aal": 1, "admins_local_only": False,
            "sso_mfa_contexts": []}
    vals.update(over)
    doc = "<enterprise version='1'/>"
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, toggles_on, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, sso_client_sliding_s, sso_client_abs_s, "
        "  max_sessions_per_user, audit_keep_days, " + ", ".join(vals) +
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, '{}', 0, 1800, 28800, 86400, 604800, 86400, 604800, 10, 400, "
        + ", ".join(["%s"] * len(vals)) + ") RETURNING version",
        (doc, _sha256(doc), *vals.values()),
    )
    return int(cur.fetchone()[0])


def _seed_user(cur, username: str, role_id: str) -> str:
    cur.execute("INSERT INTO identity.app_user (username, source, role_id) VALUES (%s, 'local', %s) RETURNING id",
                (username, role_id))
    return str(cur.fetchone()[0])


def test_rc5_active_admin_exists_counts_the_builtin_administrator_role_only(pg_role_conn, su):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('cust_adm', 'Custom', false, false)")
            cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) "
                        "VALUES ('cust_adm', 'function', 'system.logs', 2)")
            cur.execute("SELECT admin_class FROM policy.role WHERE id = 'cust_adm'")
            assert cur.fetchone() == (True,)
            _seed_user(cur, "deleg", "cust_adm")

    svc_r = pg_role_conn("sw_service_r")
    q = "SELECT active_admin_exists FROM ctx.public_policy()"
    with svc_r.transaction():
        assert svc_r.execute(q).fetchone() == (False,)
    with owner.transaction():
        with owner.cursor() as cur:
            boss = _seed_user(cur, "boss", "administrator")
    with svc_r.transaction():
        assert svc_r.execute(q).fetchone() == (True,)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (boss,))
    with svc_r.transaction():
        assert svc_r.execute(q).fetchone() == (False,)
