"""Database tests for delegated administration judged per target account: ctx.is_builtin_admin, ctx.may_manage,
ctx.visible_users for RW holders, and the account writes that follow them (unlock, markers, session revocation,
service-account disable); all sessions stay the built-in administrator's."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


def _seed_policy(cur, *, admin_min_aal: int = 1) -> None:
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
        "  1800, 28800, 86400, 604800, 86400, 604800, 10, 1, %s, 400"
        ")",
        (doc, _sha256(doc), admin_min_aal),
    )


def _seed_role(cur, role_id: str, functions: dict[str, int]) -> None:
    cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, false)", (role_id, role_id))
    for fn, lvl in functions.items():
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, 'function', %s, %s)",
            (role_id, fn, lvl),
        )


def _seed_user(cur, username: str, role_id: str, *, must_change_password: bool = False) -> str:
    cur.execute(
        "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active, must_change_password) "
        "VALUES (%s, %s, %s, 'local', %s, true, %s) RETURNING id",
        (username, username, f"{username}@example.test", role_id, must_change_password),
    )
    return str(cur.fetchone()[0])


def _seed_session(cur, user_id: str, *, aal: int = 1) -> bytes:
    """A browser session stored as session_mint stores it (sha256 of the presented hash); returns the presented hash."""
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


def _seed_lockout(cur, user_id: str) -> None:
    cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", ("acct:" + user_id,))
    cur.execute(
        "INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour'), "
        "(%s, now() + interval '1 hour')",
        (f"known:{user_id}|10.0.0.0/24", f"delay:{user_id}|10.0.0.0/24"),
    )


def _as(conn, tok: bytes, stmt: str, params=()) -> tuple[str, object]:
    """In `tok`'s user context on `conn`: ('', first column) when `stmt` runs, (SQLSTATE, None) when refused."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
            assert cur.fetchone() is not None
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
                    row = cur.fetchone()
                    return "", (row[0] if row else None)
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?"), None


def _world(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    w: dict = {}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=2)
            _seed_role(cur, "peer_role", {"spools.inventory": 1})
            _seed_role(cur, "wider", {"printers.control": 2})
            _seed_role(cur, "peer_adm", {"system.logs": 2})                     # administrator-class
            _seed_role(cur, "deleg", {"spools.inventory": 2, "enterprise.users": 2, "system.logs": 2})
            cur.execute("SELECT id, admin_class FROM policy.role WHERE id IN ('deleg', 'peer_adm', 'peer_role')")
            assert dict(cur.fetchall()) == {"deleg": True, "peer_adm": True, "peer_role": False}
            w["deleg"] = _seed_user(cur, "deleg", "deleg")
            w["d1"] = _seed_session(cur, w["deleg"], aal=1)
            w["d2"] = _seed_session(cur, w["deleg"], aal=2)
            w["d_restricted"] = _seed_session(cur, _seed_user(cur, "deleg_mcp", "deleg", must_change_password=True),
                                              aal=2)
            w["admin"] = _seed_user(cur, "boss", "administrator")
            w["a2"] = _seed_session(cur, w["admin"], aal=2)
            for name, role in (("peer", "peer_role"), ("wide", "wider"), ("adm_peer", "peer_adm"),
                               ("boss2", "administrator")):
                w[name] = _seed_user(cur, name, role)
                _seed_session(cur, w[name])
                _seed_lockout(cur, w[name])
    return owner, w


def test_may_manage_follows_the_rw_right_the_subset_rule_the_floors_and_never_the_builtin_administrator(
        pg_role_conn):
    _owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    q = "SELECT ctx.may_manage(%s, 'enterprise.users')"
    # aal 1: a non-administrator-class peer it covers, nothing else (administrator-class peers need admin_min_aal 2)
    assert [_as(svc, w["d1"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [True, False, False, False]
    assert [_as(svc, w["d2"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [True, False, True, False]
    assert _as(svc, w["d2"], "SELECT ctx.may_manage(%s, 'spools.inventory')", (w["peer"],))[1] is True
    assert _as(svc, w["d2"], "SELECT ctx.may_manage(%s, 'printers.control')", (w["peer"],))[1] is False   # no RW
    assert _as(svc, w["d_restricted"], q, (w["peer"],))[1] is False
    assert _as(svc, w["d2"], "SELECT ctx.is_builtin_admin()")[1] is False
    assert [_as(svc, w["a2"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [True] * 4
    assert _as(svc, w["a2"], "SELECT ctx.is_builtin_admin()")[1] is True

    # visible_users: the managed administrator-class peer joins the list, the built-in administrator never does
    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (w["d2"],))
            cur.execute("SELECT ctx.visible_users('enterprise.users')")
            seen = {r[0] for r in cur.fetchall()}
            assert {w["peer"], w["wide"], w["adm_peer"]} <= seen and w["boss2"] not in seen and w["admin"] not in seen
            cur.execute("SELECT ctx.begin_user(%s)", (w["d1"],))
            cur.execute("SELECT ctx.visible_users('enterprise.users')")
            assert w["adm_peer"] not in {r[0] for r in cur.fetchall()}


def test_account_writes_follow_may_manage_and_all_sessions_stay_the_builtin_administrators(pg_role_conn):
    owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    unlock = "SELECT api.account_unlock(%s, %s::text[])"
    markers = "SELECT api.account_markers_clear(%s)"
    revoke = "SELECT api.session_revoke_user(%s, NULL)"
    note = "SELECT api.revocation_note(%s)"

    st, n = _as(svc, w["d1"], unlock, (w["peer"], ["acct:" + w["peer"]]))
    assert st == "" and n >= 2                                     # its counter and markers
    for stmt, args in ((unlock, (w["wide"], [])), (markers, (w["wide"],)), (revoke, (w["wide"],)),
                       (note, (w["wide"],)), (unlock, (w["boss2"], [])), (revoke, (w["boss2"],)),
                       (note, (w["boss2"],)), (note, ("*",)), (unlock, (w["adm_peer"], []))):
        assert _as(svc, w["d1"], stmt, args)[0] == "42501", (stmt, args)
    assert _as(svc, w["d2"], unlock, (w["adm_peer"], ["acct:" + w["adm_peer"]]))[0] == ""
    assert _as(svc, w["d2"], note, ("*",))[0] == "42501"                 # all sessions: never a delegated caller
    assert _as(svc, w["d1"], note, (w["peer"],))[0] == ""
    st, n = _as(svc, w["d1"], revoke, (w["peer"],))
    assert st == "" and n == 1
    # the built-in administrator: every account, and all sessions
    assert _as(svc, w["a2"], unlock, (w["boss2"], ["acct:" + w["boss2"]]))[0] == ""
    st, n = _as(svc, w["a2"], revoke, (w["boss2"],))
    assert st == "" and n == 1

    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT count(*) FROM auth.network_marker WHERE key LIKE %s", (f"%{w['wide']}|%",))
            assert cur.fetchone()[0] == 2                              # the refused calls changed nothing
            cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (w["wide"],))
            assert cur.fetchone()[0] == 1
            cur.execute(
                "INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour')",
                (f"adm_delay:{w['peer']}:10.0.0.0/24",),
            )
    st, n = _as(svc, w["d1"], markers, (w["peer"],))
    assert st == "" and n == 1
    assert _as(svc, w["a2"], note, ("*",))[0] == ""                    # last: it ends every session


def test_service_account_disable_follows_the_subset_rule_and_cli_keys_stay_the_builtin_administrators(pg_role_conn):
    owner, w = _world(pg_role_conn)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with owner.transaction():
        with owner.cursor() as cur:
            ids = {}
            for name, role, owner_id, created_by in (("sa-peer", "peer_role", w["deleg"], "usr"),
                                                     ("sa-wide", "wider", w["admin"], "usr"),
                                                     ("sa-cli", "peer_role", None, "cli")):
                cur.execute(
                    "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (name, secrets.token_bytes(32), role, owner_id, created_by, future),
                )
                ids[name] = cur.fetchone()[0]
    svc = pg_role_conn("sw_service_w")
    dis = "SELECT api.sa_disable(%s, 'test')"
    assert _as(svc, w["d1"], dis, (ids["sa-peer"],))[0] == ""
    assert _as(svc, w["d1"], dis, (ids["sa-wide"],))[0] == "42501"
    assert _as(svc, w["d1"], dis, (ids["sa-cli"],))[0] == "42501"
    assert _as(svc, w["a2"], dis, (ids["sa-cli"],))[0] == ""
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT service_account_id FROM identity.service_account_disable ORDER BY 1")
            assert {r[0] for r in cur.fetchall()} == {ids["sa-peer"], ids["sa-cli"]}
