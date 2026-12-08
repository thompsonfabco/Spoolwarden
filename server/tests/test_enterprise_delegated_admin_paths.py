"""Kit paths that write one account under the per-target rule (ctx.may_manage): a delegated manager's revocation of a
managed account's sessions clears that account's markers through api.account_markers_clear, and a setup-code
unlock is one api.account_unlock call."""
from __future__ import annotations

import hashlib
import secrets

import enterprise_seal
import pytest

from spoolwarden import config, pairing, helper as setup_helper
from spoolwarden.enterprise import rbac, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.repos import roles as roles_repo
from spoolwarden.enterprise.store.repos import sessions as sessions_repo

ADMIN_PW = "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    sessions.clear_rate_limits()
    try:
        yield
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


def _token(user: dict) -> tuple[str, bytes]:
    tok, _ = enterprise_seal.mint_test_session(users.get_user(user["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    return tok, hashlib.sha256(tok.encode("utf-8")).digest()


def _left(pg_role_conn, keys) -> set[str]:
    with pg_role_conn("postgres") as conn:
        rows = conn.execute("SELECT key FROM auth.attempt_counter WHERE key = ANY (%s) UNION ALL "
                            "SELECT key FROM auth.network_marker WHERE key = ANY (%s)",
                            (list(keys), list(keys))).fetchall()
    return {r[0] for r in rows}


def _seed_lockout(pg_role_conn, user_id: str) -> list[str]:
    markers = [f"known:{user_id}|203.0.113.0/24", f"delay:{user_id}|203.0.113.7"]
    with pg_role_conn("postgres") as conn:
        conn.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", (users.lockout_key_for_account(user_id),))
        for key in markers:
            conn.execute("INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour')", (key,))
        conn.commit()
    return [users.lockout_key_for_account(user_id), *markers]


def test_a_delegated_manager_revokes_a_managed_accounts_sessions_and_markers(pg_role_conn):
    """Before: revoke_user_sessions cleared the account's known: markers through api.marker_delete_prefix, which only
    the built-in administrator may call, so a delegated manager's revocation failed with PermissionDenied."""
    with get_store("helper").write.helper() as tx:
        roles_repo.create_role(tx, role_id="usermgr", name="User manager",
                               sections=dict(rbac.BUILTIN_ROLES["operator"]["sections"]),
                               functions={**rbac.BUILTIN_ROLES["operator"]["functions"], "enterprise.users": rbac.RW})
    mgr = users.create_user("mona", "usermgr", password="Mn5-willow-garnet-34")
    users.create_user("boss", "administrator", password=ADMIN_PW)
    vic = users.create_user("victor", "operator", password="Wd8-cedar-lagoon-27")
    vic_tok, vic_h = _token(vic)
    markers = _seed_lockout(pg_role_conn, vic["id"])[1:]
    _tok, mgr_h = _token(mgr)

    with get_store("service").write.user(mgr_h) as (tx, _row):
        assert sessions.revoke_user_sessions(vic["id"], tx=tx) >= 1
    assert _left(pg_role_conn, markers) == set()
    with get_store("service").read.user(vic_h) as (_rtx, row):
        assert row is None                                         # its session no longer opens a context


def test_a_setup_code_unlock_is_one_account_unlock_call(pg_role_conn):
    """An administrator-level setup code unlocks an account (its counter and markers) and writes one unlock event; a
    setup code below administrator level is refused and changes nothing."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    vic = users.create_user("victor", "operator", password="Wd8-cedar-lagoon-27")
    grants = {True: secrets.token_bytes(32), False: secrets.token_bytes(32)}
    with get_store("helper").write.helper() as tx:
        for admin_level, ref in grants.items():
            sessions_repo.code_grant_issue(tx, ref_hash=ref, client="127.0.0.1", admin_level=admin_level, ttl_s=60)

    keys = _seed_lockout(pg_role_conn, vic["id"])
    with pytest.raises(PermissionDenied):
        with get_store("service").write.setup_code(grants[False], "127.0.0.1") as tx:
            users.clear_user_fails(vic["id"], tx=tx)
    assert _left(pg_role_conn, keys) == set(keys)

    with get_store("service").write.setup_code(grants[True], "127.0.0.1") as tx:
        assert users.clear_user_fails(vic["id"], tx=tx) >= len(keys)
    assert _left(pg_role_conn, keys) == set()
    with pg_role_conn("postgres") as conn:
        n = conn.execute("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.user_changed' "
                         "AND 'unlock' = ANY (value_values) AND %s = ANY (value_values)", (vic["id"],)).fetchone()[0]
    assert n == 1
