"""Database tests for the own-account rule on the counter and marker writers (W-12): no context clears its own
account, and for a service account context its own account is the key's owner."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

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


def _seed_session(cur, user_id: str, *, aal: int = 1) -> bytes:
    presented = secrets.token_bytes(32)
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
        "VALUES (%s, %s, 'browser', 'web', 'local', %s, %s, false, %s, %s, %s, 1800, 0)",
        (_sha256(presented), user_id, ["pwd"] if aal < 2 else ["pwd", "otp"], aal,
         now, now + timedelta(hours=1), now + timedelta(hours=8)),
    )
    return presented


def _seed_lockout(cur, user_id: str) -> None:
    cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", ("acct:" + user_id,))
    cur.execute(
        "INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour'), "
        "(%s, now() + interval '1 hour'), (%s, now() + interval '1 hour')",
        (f"known:{user_id}|net:0123456789abcdef", f"delay:{user_id}|net:a:0123456789abcdef",
         f"delay:acct:{user_id}|net:a:0123456789abcdef"),
    )


def _lockout_rows(su, user_id: str) -> tuple[int, int]:
    """(attempt counters, markers) of `user_id` as the superuser sees them (no row rules)."""
    cur = su.cursor()
    cur.execute("SELECT count(*) FROM auth.attempt_counter WHERE key = %s", ("acct:" + user_id,))
    counters = int(cur.fetchone()[0])
    cur.execute("SELECT count(*) FROM auth.network_marker WHERE key LIKE %s OR key LIKE %s OR key LIKE %s",
                (f"known:{user_id}|%", f"delay:{user_id}|%", f"delay:acct:{user_id}|%"))
    return counters, int(cur.fetchone()[0])


def _run(conn, opener: str, tok: bytes, stmt: str, params=()) -> str:
    """In the context `opener` opens with `tok` on `conn`: '' when `stmt` runs, else its SQLSTATE."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(opener, (tok,))
            assert cur.fetchone() is not None
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
                    return ""
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?")


_AS_USER = "SELECT user_id FROM ctx.begin_user(%s)"
_AS_KEY = "SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)"


def _world(pg_role_conn) -> dict:
    owner = pg_role_conn("sw_owner")
    w: dict = {"owner": owner}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            w["boss"] = _seed_user(cur, "boss", "administrator")
            w["boss_tok"] = _seed_session(cur, w["boss"])
            w["other"] = _seed_user(cur, "other", "operator")
            # a key whose row holds the built-in administrator role (set directly here), owned by boss
            w["key_tok"] = secrets.token_bytes(32)
            cur.execute(
                "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                "VALUES ('boss-key', %s, 'administrator', %s, 'usr', now() + interval '30 days')",
                (_sha256(w["key_tok"]), w["boss"]),
            )
            _seed_lockout(cur, w["boss"])
            _seed_lockout(cur, w["other"])
    return w


def test_w12_marker_delete_prefix_refuses_a_prefix_reaching_the_callers_own_account(pg_role_conn, su):
    w = _world(pg_role_conn)
    boss, other = w["boss"], w["other"]
    svc_w = pg_role_conn("sw_service_w")
    q = "SELECT api.marker_delete_prefix(%s)"
    for prefix in (f"known:{boss}|", f"delay:{boss}|", f"delay:acct:{boss}|", f"adm_delay:{boss}:",
                   "known:", "delay:", f"known:{boss}|net:"):
        assert _run(svc_w, _AS_USER, w["boss_tok"], q, (prefix,)) == "42501", prefix
    assert _lockout_rows(su, boss) == (1, 3)
    # another account's markers stay the built-in administrator's to clear
    assert _run(svc_w, _AS_USER, w["boss_tok"], q, (f"known:{other}|",)) == ""
    assert _run(svc_w, _AS_USER, w["boss_tok"], q, (f"delay:acct:{other}|",)) == ""
    assert _lockout_rows(su, other) == (1, 1)


def test_w12_a_service_account_context_never_clears_its_key_owners_account(pg_role_conn, su):
    w = _world(pg_role_conn)
    boss, other = w["boss"], w["other"]
    svc_w = pg_role_conn("sw_service_w")
    for stmt, params in (
        ("SELECT api.account_unlock(%s, %s)", (boss, [f"acct:{boss}"])),
        ("SELECT api.attempt_clear(%s, NULL)", ([f"acct:{boss}"],)),
        ("SELECT api.attempt_clear(NULL, %s)", ([f"adm_fail:{boss}:"],)),
        ("SELECT api.marker_delete_prefix(%s)", (f"known:{boss}|",)),
        ("SELECT api.marker_delete_prefix(%s)", (f"delay:{boss}|",)),
    ):
        assert _run(svc_w, _AS_KEY, w["key_tok"], stmt, params) == "42501", (stmt, params)
    assert _lockout_rows(su, boss) == (1, 3)
    # nor any other account: a key never administers accounts and is never the built-in administrator, whatever role
    # its row holds (ctx._may_manage_p, ctx._is_admin_p)
    assert _run(svc_w, _AS_KEY, w["key_tok"], "SELECT api.attempt_clear(%s, NULL)", ([f"acct:{other}"],)) == "42501"
    assert _run(svc_w, _AS_KEY, w["key_tok"], "SELECT api.marker_delete_prefix(%s)", (f"known:{other}|",)) == "42501"
    assert _run(svc_w, _AS_KEY, w["key_tok"], "SELECT api.account_unlock(%s, %s)",
                (other, [f"acct:{other}"])) == "42501"
    assert _run(svc_w, _AS_KEY, w["key_tok"], "SELECT api.marker_delete_prefix(%s)",
                (f"delay:acct:{other}|",)) == "42501"
    assert _lockout_rows(su, other) == (1, 3)
