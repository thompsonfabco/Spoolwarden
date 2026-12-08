"""Database tests for who may change another account: a service account's key never administers accounts nor disables
keys (its manager-level reads stay) and is never administrator level; a user may always disable its own keys;
ctx.has answers for functions only, never for a section name; and a write on another account needs admin_min_aal."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from spoolwarden.enterprise.auth import policy_eval


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


def _seed_policy(cur, *, admin_min_aal: int = 1, manager_min_aal: int = 1) -> None:
    doc = "<enterprise version='1'/>"
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "  toggles_on, admins_local_only, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "  manager_min_aal, admin_min_aal, audit_keep_days"
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, '{}', false, 0, "
        "  1800, 28800, 86400, 604800, 86400, 604800, 10, %s, %s, 400"
        ")",
        (doc, _sha256(doc), manager_min_aal, admin_min_aal),
    )


def _seed_role(cur, role_id: str, grants: dict[str, int], scope: str = "function") -> None:
    cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, false)", (role_id, role_id))
    for name, lvl in grants.items():
        cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, %s, %s, %s)",
                    (role_id, scope, name, lvl))


def _seed_user(cur, username: str, role_id: str) -> str:
    cur.execute(
        "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
        "VALUES (%s, %s, %s, 'local', %s, true) RETURNING id",
        (username, username, f"{username}@example.test", role_id),
    )
    return str(cur.fetchone()[0])


def _seed_session(cur, user_id: str, *, aal: int = 1) -> bytes:
    presented = secrets.token_bytes(32)
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
        "VALUES (%s, %s, 'browser', 'web', 'local', %s, %s, false, %s, %s, %s, 1800, 0)",
        (_sha256(presented), user_id, ["pwd", "otp"] if aal >= 2 else ["pwd"], aal,
         now, now + timedelta(hours=1), now + timedelta(hours=8)),
    )
    return presented


def _seed_key(cur, name: str, role_id: str, owner_id: str) -> tuple[str, bytes]:
    """A key stored as the kit stores it (sha256 of the presented hash); returns (its id, the presented hash)."""
    presented = secrets.token_bytes(32)
    cur.execute(
        "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
        "VALUES (%s, %s, %s, %s, 'usr', now() + interval '30 days') RETURNING id",
        (name, _sha256(presented), role_id, owner_id),
    )
    return str(cur.fetchone()[0]), presented


def _run(conn, opener: str, tok, stmt: str, params=()) -> tuple[str, object]:
    """In the context `opener` opens with `tok`: ('', first column) when `stmt` runs, (SQLSTATE, None) when refused."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(opener, (tok,))
            assert cur.fetchone() is not None
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
                    row = cur.fetchone()
                    return "", (row[0] if row else None)
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?"), None


_USER = "SELECT user_id FROM ctx.begin_user(%s)"
_KEY = "SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)"
_UNLOCK = "SELECT api.account_unlock(%s, %s::text[])"
_REVOKE_USER = "SELECT api.session_revoke_user(%s, NULL)"
_DISABLE = "SELECT api.sa_disable(%s, 'test')"


def _world(pg_role_conn, *, admin_min_aal: int = 1, manager_min_aal: int = 1) -> tuple[object, dict]:
    owner = pg_role_conn("sw_owner")
    w: dict = {}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=admin_min_aal, manager_min_aal=manager_min_aal)
            _seed_role(cur, "peer_role", {"spools.inventory": 1})
            _seed_role(cur, "deleg", {"spools.inventory": 2, "enterprise.users": 2})
            w["peer"] = _seed_user(cur, "peer", "peer_role")
            _seed_session(cur, w["peer"])
            w["deleg"] = _seed_user(cur, "deleg", "deleg")
            w["d1"] = _seed_session(cur, w["deleg"], aal=1)
            w["d3"] = _seed_session(cur, w["deleg"], aal=3)
            w["boss"] = _seed_user(cur, "boss", "administrator")
            w["k_users"], w["k_users_tok"] = _seed_key(cur, "k-users", "deleg", w["deleg"])
            w["k_peer"], w["k_peer_tok"] = _seed_key(cur, "k-peer", "peer_role", w["deleg"])
            w["k_admin"], w["k_admin_tok"] = _seed_key(cur, "k-admin", "administrator", w["boss"])
            # an owner without enterprise.users RW, and its own key
            w["plain"] = _seed_user(cur, "plain", "peer_role")
            w["p1"] = _seed_session(cur, w["plain"], aal=1)
            w["k_plain"], _tok = _seed_key(cur, "k-plain", "peer_role", w["plain"])
    return owner, w


def _session_count(owner, user_id: str) -> int:
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (user_id,))
            return int(cur.fetchone()[0])


def test_a1_4_a_key_with_enterprise_users_rw_manages_no_account_and_keeps_its_manager_reads(pg_role_conn):
    """Before: ctx.may_manage held for a key holding enterprise.users RW, so api.session_revoke_user ended another
    account's sessions for it. Now a key manages no account; its manager-level reads stay."""
    owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    assert _run(svc, _KEY, w["k_users_tok"], _UNLOCK, (w["peer"], ["acct:" + w["peer"]]))[0] == "42501"
    assert _run(svc, _KEY, w["k_users_tok"], _REVOKE_USER, (w["peer"],))[0] == "42501"
    assert _session_count(owner, w["peer"]) == 1
    assert _run(pg_role_conn("sw_helper_w"), _USER, w["d1"], "SELECT ctx.may_manage(%s, 'enterprise.users')",
                (w["peer"],)) == ("", True)                      # the same role in a user context still manages
    svc_r = pg_role_conn("sw_service_r")
    assert _run(svc_r, _KEY, w["k_users_tok"], "SELECT ctx.at_least('manager', 'enterprise.users')") == ("", True)
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute(_KEY, (w["k_users_tok"],))
            assert cur.fetchone() is not None
            cur.execute("SELECT ctx.visible_users('enterprise.users')")
            assert w["peer"] in {r[0] for r in cur.fetchall()}


def test_a1_4_a_key_holding_the_administrator_role_is_not_administrator_level(pg_role_conn):
    """Before: a key holding the built-in administrator role was administrator level in SQL (ctx.is_admin) and so
    unlocked any account and ended its sessions. Now it is not."""
    owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    assert _run(svc, _KEY, w["k_admin_tok"], "SELECT ctx.is_admin()") == ("", False)
    assert _run(svc, _KEY, w["k_admin_tok"], "SELECT ctx.is_builtin_admin()") == ("", False)
    assert _run(svc, _KEY, w["k_admin_tok"], _UNLOCK, (w["peer"], ["acct:" + w["peer"]]))[0] == "42501"
    assert _run(svc, _KEY, w["k_admin_tok"], _REVOKE_USER, (w["peer"],))[0] == "42501"
    assert _session_count(owner, w["peer"]) == 1


def test_a1_5_a_key_cannot_disable_its_owners_other_key_and_the_owner_can(pg_role_conn):
    """Before: a key holding enterprise.users RW disabled its owner's other key, and an owner without enterprise.users
    RW could not disable its own key. Now a key disables no key, and a user may always disable its own keys."""
    owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    assert _run(svc, _KEY, w["k_users_tok"], _DISABLE, (w["k_peer"],))[0] == "42501"
    assert _run(svc, _KEY, w["k_users_tok"], _DISABLE, (w["k_users"],))[0] == "42501"     # nor itself
    assert _run(svc, _USER, w["p1"], _DISABLE, (w["k_plain"],))[0] == ""              # no RW: its own key
    assert _run(svc, _USER, w["p1"], _DISABLE, (w["k_peer"],))[0] == "42501"          # another account's key
    assert _run(svc, _USER, w["d1"], _DISABLE, (w["k_peer"],))[0] == ""               # the owner
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT service_account_id FROM identity.service_account_disable")
            assert {r[0] for r in cur.fetchall()} == {w["k_plain"], w["k_peer"]}


def test_a1_6_ctx_has_with_a_section_name_is_false_for_every_role(pg_role_conn):
    """Before: ctx.has('devices', 2) matched a section grant on 'devices', so a section name passed as a function.
    Now ctx.has answers only for a row of policy.function."""
    owner = pg_role_conn("sw_owner")
    toks: dict[str, bytes] = {}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            _seed_role(cur, "sect_devices", {"devices": 2, "spools": 2}, scope="section")
            cur.execute("SELECT id FROM policy.role WHERE NOT device ORDER BY id")
            for (role_id,) in cur.fetchall():
                toks[role_id] = _seed_session(cur, _seed_user(cur, f"u_{role_id.replace('-', '_')}", role_id), aal=3)
    assert {"administrator", "sect_devices"} <= set(toks)
    svc_r = pg_role_conn("sw_service_r")
    q = "SELECT ARRAY[ctx.has('devices', 2::smallint), ctx.has('devices', 1::smallint), ctx.has('spools', 2::smallint)]"
    for role_id, tok in toks.items():
        assert _run(svc_r, _USER, tok, q) == ("", [False, False, False]), role_id
    # a section grant still reaches the functions of its section
    assert _run(svc_r, _USER, toks["sect_devices"], "SELECT ctx.has('devices.paired', 2::smallint)") == ("", True)


def test_a1_11_an_aal1_delegated_user_is_refused_the_unlock_at_manager_floor_1_and_admin_floor_2(pg_role_conn):
    """Before: a write on a non-administrator-class account took manager_min_aal, so with manager floor 1 an aal-1
    holder of enterprise.users RW unlocked it. Now every write on another account takes admin_min_aal."""
    _owner, w = _world(pg_role_conn, manager_min_aal=1, admin_min_aal=2)
    svc = pg_role_conn("sw_service_w")
    assert _run(svc, _USER, w["d1"], _UNLOCK, (w["peer"], ["acct:" + w["peer"]]))[0] == "42501"
    assert _run(svc, _USER, w["d3"], _UNLOCK, (w["peer"], ["acct:" + w["peer"]]))[0] == ""
    pol = {"sessions": {"manager_min_aal": 1, "admin_min_aal": 2}}
    user1 = {"kind": "user", "aal": 1, "directory": False}
    assert policy_eval.floor_ok(user1, "manage", pol, target_admin=False) is False
    assert policy_eval.floor_ok(user1, "manager", pol) is True                  # manager-level reads stay at 1
    assert policy_eval.floor_aal("manage", pol, target_admin=False) == 2
