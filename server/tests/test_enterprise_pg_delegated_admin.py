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


def _world(pg_role_conn, *, manager_min_aal: int = 1):
    owner = pg_role_conn("sw_owner")
    w: dict = {}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=2, manager_min_aal=manager_min_aal)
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
    svc = pg_role_conn("sw_helper_w")                        # ctx.may_manage: sw_api and the helper roles only
    q = "SELECT ctx.may_manage(%s, 'enterprise.users')"
    # aal 1: nothing, as every write on another account needs admin_min_aal 2 (enterprise.users is administrator-class)
    assert [_as(svc, w["d1"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [False] * 4
    assert [_as(svc, w["d2"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [True, False, True, False]
    assert _as(svc, w["d2"], "SELECT ctx.may_manage(%s, 'spools.inventory')", (w["peer"],))[1] is True
    assert _as(svc, w["d2"], "SELECT ctx.may_manage(%s, 'printers.control')", (w["peer"],))[1] is False   # no RW
    assert _as(svc, w["d_restricted"], q, (w["peer"],))[1] is False
    assert _as(svc, w["d2"], "SELECT ctx.is_builtin_admin()")[1] is False
    assert [_as(svc, w["a2"], q, (w[t],))[1] for t in ("peer", "wide", "adm_peer", "boss2")] == [True] * 4
    assert _as(svc, w["a2"], "SELECT ctx.is_builtin_admin()")[1] is True

    # visible_users: the managed administrator-class peer joins the list, the built-in administrator never does. The
    # reading roles cannot call ctx.may_manage (nor ctx.role_is_subset); visible_users uses the internal
    # ctx._may_manage_p inside its definer, so it still works for them.
    for role in ("sw_service_r", "sw_web_r"):
        conn = pg_role_conn(role)
        for stmt in ("SELECT ctx.may_manage('usr_x', 'enterprise.users')",
                     "SELECT ctx.role_is_subset('viewer', 'operator')"):
            with conn.transaction():
                with conn.cursor() as cur:
                    try:
                        with conn.transaction():
                            cur.execute(stmt)
                        state = ""
                    except Exception as exc:  # noqa: BLE001
                        state = getattr(exc, "sqlstate", "?")
            assert state == "42501", (role, stmt)
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_catalog.pg_policies "
            "WHERE (qual LIKE '%%may_manage(%%' OR with_check LIKE '%%may_manage(%%') "
            "  AND roles <> '{sw_api}'::name[]"
        )
        assert cur.fetchone()[0] == 0          # only sw_api's own policies (its session delete) call the predicate
        cur.execute(
            "SELECT count(*) FROM pg_catalog.pg_views "
            "WHERE schemaname LIKE 'v\\_%%' AND definition LIKE '%%may_manage(%%'"
        )
        assert cur.fetchone()[0] == 0
    owner.rollback()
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

    for stmt, args in ((unlock, (w["peer"], [])), (revoke, (w["peer"],)), (note, (w["peer"],))):
        assert _as(svc, w["d1"], stmt, args)[0] == "42501", (stmt, args)          # below admin_min_aal
    st, n = _as(svc, w["d2"], unlock, (w["peer"], ["acct:" + w["peer"]]))
    assert st == "" and n >= 2                                     # its counter and markers
    for stmt, args in ((unlock, (w["wide"], [])), (markers, (w["wide"],)), (revoke, (w["wide"],)),
                       (note, (w["wide"],)), (unlock, (w["boss2"], [])), (revoke, (w["boss2"],)),
                       (note, (w["boss2"],)), (note, ("*",))):
        assert _as(svc, w["d2"], stmt, args)[0] == "42501", (stmt, args)
    assert _as(svc, w["d2"], unlock, (w["adm_peer"], ["acct:" + w["adm_peer"]]))[0] == ""
    assert _as(svc, w["d2"], note, ("*",))[0] == "42501"                 # all sessions: never a delegated caller
    assert _as(svc, w["d2"], note, (w["peer"],))[0] == ""
    st, n = _as(svc, w["d2"], revoke, (w["peer"],))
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
    assert _as(svc, w["d1"], markers, (w["peer"],))[0] == "42501"
    st, n = _as(svc, w["d2"], markers, (w["peer"],))
    assert st == "" and n == 1
    assert _as(svc, w["a2"], note, ("*",))[0] == ""                    # last: it ends every session


def test_service_account_disable_follows_the_subset_rule_and_cli_keys_stay_the_builtin_administrators(pg_role_conn):
    owner, w = _world(pg_role_conn)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with owner.transaction():
        with owner.cursor() as cur:
            ids = {}
            for name, role, owner_id, created_by in (("sa-peer", "peer_role", w["peer"], "usr"),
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
    assert _as(svc, w["d2"], dis, (ids["sa-peer"],))[0] == ""
    assert _as(svc, w["d2"], dis, (ids["sa-wide"],))[0] == "42501"
    assert _as(svc, w["d2"], dis, (ids["sa-cli"],))[0] == "42501"
    assert _as(svc, w["a2"], dis, (ids["sa-cli"],))[0] == ""
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT service_account_id FROM identity.service_account_disable ORDER BY 1")
            assert {r[0] for r in cur.fetchall()} == {ids["sa-peer"], ids["sa-cli"]}


def test_a_prefix_marker_delete_is_maintenance_or_the_builtin_administrator_and_sign_in_has_its_own(pg_role_conn):
    """Before: the sign-in task could delete any markers by prefix (api.marker_delete_prefix). Now a prefix delete is
    the helper's maintenance (ctx.is_root_task) or the built-in administrator's, never the service's maintenance, and
    a sign-in lifts only one account's administrator delay on one address (api.signin_admin_delay_clear)."""
    owner, w = _world(pg_role_conn)
    uid = w["boss2"]
    keys = [f"adm_delay:{uid}:10.0.0.1|", f"adm_delay:{uid}:10.0.0.10|", f"adm_delay:{w['peer']}:10.0.0.1|"]
    with owner.transaction():
        with owner.cursor() as cur:
            for k in keys:
                cur.execute("INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour')", (k,))

    svc = pg_role_conn("sw_service_w")

    def in_task(task: str, stmt: str, params=()) -> tuple[str, object]:
        with svc.transaction():
            with svc.cursor() as cur:
                cur.execute("SELECT ctx.begin_task(%s)", (task,))
                assert cur.fetchone() == (True,)
                try:
                    with svc.transaction():
                        cur.execute(stmt, params)
                        return "", cur.fetchone()[0]
                except Exception as exc:  # noqa: BLE001
                    return str(getattr(exc, "sqlstate", "") or "?"), None

    assert in_task("signin", "SELECT api.marker_delete_prefix(%s)", ("adm_delay:",))[0] == "42501"
    assert in_task("maintenance", "SELECT api.signin_admin_delay_clear(%s, '10.0.0.1')", (uid,))[0] == "42501"
    assert in_task("signin", "SELECT api.signin_admin_delay_clear(%s, '10.0.0.1|x')", (uid,))[0] == "22023"
    assert in_task("signin", "SELECT api.signin_admin_delay_clear(%s, '10.0.0.1')", (uid,)) == ("", 1)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT key FROM auth.network_marker WHERE key = ANY (%s)", (keys,))
            assert {r[0] for r in cur.fetchall()} == set(keys[1:])     # the other address and account stay
    assert in_task("maintenance", "SELECT api.marker_delete_prefix(%s)", ("adm_delay:",))[0] == "42501"
    assert _as(svc, w["a2"], "SELECT api.marker_delete_prefix(%s)", (f"adm_delay:{uid}:",)) == ("", 1)


def test_attempt_clear_one_account_form_follows_may_manage(pg_role_conn):
    """Before: api.attempt_clear was the built-in administrator's only. Now a caller that may manage one account may
    clear that account's own counters (named by its acct: key) and its adm_fail: prefix; nothing of another account."""
    owner, w = _world(pg_role_conn)
    with owner.transaction():
        with owner.cursor() as cur:
            for uid in (w["peer"], w["wide"]):
                cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s), (%s)",
                            (uid, f"adm_fail:{uid}:10.0.0.1"))
    svc = pg_role_conn("sw_service_w")
    clear = "SELECT api.attempt_clear(%s::text[], %s::text[])"
    peer, wide = w["peer"], w["wide"]
    for keys, prefixes in (([f"acct:{wide}", wide], []),                   # an account it may not manage
                           ([f"acct:{peer}", f"acct:{wide}"], []),         # two accounts
                           ([f"acct:{peer}", wide], []),                   # a key of another account
                           ([f"acct:{peer}"], [f"adm_fail:{wide}:"]),      # a prefix of another account
                           ([peer], [])):                                  # no account named
        assert _as(svc, w["d2"], clear, (keys, prefixes))[0] == "42501", (keys, prefixes)
    assert _as(svc, w["d1"], clear, ([f"acct:{peer}"], []))[0] == "42501"          # below admin_min_aal
    assert _as(svc, w["d2"], clear, ([f"acct:{peer}", f"acct:{peer}", peer], [f"adm_fail:{peer}:"])) == ("", 3)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT key FROM auth.attempt_counter WHERE key LIKE %s OR key LIKE %s",
                        (f"%{peer}%", f"%{wide}%"))
            assert {r[0] for r in cur.fetchall()} == {f"acct:{wide}", wide, f"adm_fail:{wide}:10.0.0.1"}
    assert _as(svc, w["a2"], clear, ([f"acct:{wide}", wide], [f"adm_fail:{wide}:"])) == ("", 3)


def test_sa_disable_applies_the_manage_floor_to_other_accounts_keys(pg_role_conn):
    """Before: the database applied no floor to a key whose role is not administrator-class. Now it applies the floor
    for writes on another account, admin_min_aal: with it at 2, an aal-1 holder of enterprise.users RW whose role
    covers the key's is refused another account's key, and at aal 2 it disables the key."""
    owner, w = _world(pg_role_conn, manager_min_aal=2)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                "VALUES ('sa-peer', %s, 'peer_role', %s, 'usr', %s) RETURNING id",
                (secrets.token_bytes(32), w["peer"], future),
            )
            sa_id = cur.fetchone()[0]
    svc = pg_role_conn("sw_service_w")
    assert _as(pg_role_conn("sw_helper_w"), w["d1"], "SELECT ctx.may_manage(%s, 'enterprise.users')", (w["peer"],))[1] is False   # floor 2
    assert _as(svc, w["d1"], "SELECT api.sa_disable(%s, 'test')", (sa_id,))[0] == "42501"
    assert _as(svc, w["d2"], "SELECT api.sa_disable(%s, 'test')", (sa_id,))[0] == ""


def _sid(owner, presented: bytes) -> str:
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT id FROM auth.session WHERE token_hash = %s", (_sha256(presented),))
            return cur.fetchone()[0]


def test_one_session_revoke_follows_may_manage_and_ones_own_session_stays_revocable(pg_role_conn):
    """Before: api.session_revoke let a role with enterprise.users READ delete a session of any account it could read,
    whatever that account's role. Now another account's session needs ctx.may_manage (RW and the subset rule); one's
    own session stays revocable."""
    owner, w = _world(pg_role_conn)
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "ro_mgr", {"spools.inventory": 2, "enterprise.users": 1})
            w["ro"] = _seed_session(cur, _seed_user(cur, "ro_mgr", "ro_mgr"), aal=2)
            peer_tok = _seed_session(cur, w["peer"])
            wide_tok = _seed_session(cur, w["wide"])
    revoke = "SELECT api.session_revoke(%s)"
    svc = pg_role_conn("sw_service_w")
    assert _as(svc, w["ro"], revoke, (_sid(owner, peer_tok),)) == ("", False)      # reading rights alone
    assert _as(svc, w["d1"], revoke, (_sid(owner, wide_tok),)) == ("", False)      # not a subset
    assert _as(svc, w["d1"], revoke, (_sid(owner, peer_tok),)) == ("", False)      # below admin_min_aal
    assert _as(svc, w["d2"], revoke, (_sid(owner, peer_tok),)) == ("", True)       # may manage
    own = _sid(owner, w["d2"])
    assert _as(svc, w["d1"], revoke, (own,)) == ("", True)                         # its own account's session
    assert _as(svc, w["d1"], "SELECT api.session_revoke_user(%s, NULL)", (w["deleg"],))[0] == ""


def test_may_manage_refuses_ones_own_account_for_every_role(pg_role_conn):
    """Managing one's own account (password, factors, unlock, role, active) is refused for every role, the built-in
    administrator included."""
    owner, w = _world(pg_role_conn)
    svc = pg_role_conn("sw_service_w")
    hw = pg_role_conn("sw_helper_w")                         # ctx.may_manage: sw_api and the helper roles only
    q = "SELECT ctx.may_manage(%s, 'enterprise.users')"
    assert _as(hw, w["d2"], q, (w["deleg"],)) == ("", False)
    assert _as(hw, w["a2"], q, (w["admin"],)) == ("", False)
    assert _as(hw, w["a2"], q, (w["peer"],)) == ("", True)
    assert _as(svc, w["a2"], "SELECT api.account_unlock(%s, %s::text[])", (w["admin"], []))[0] == "42501"
    assert _as(svc, w["a2"], "SELECT api.account_markers_clear(%s)", (w["admin"],))[0] == "42501"
    assert _as(svc, w["d2"], "SELECT api.account_unlock(%s, %s::text[])", (w["deleg"], []))[0] == "42501"


def test_sa_disable_keeps_administrator_keys_for_the_builtin_administrator_and_the_admin_floor(pg_role_conn):
    """Before: a custom role holding every permission disabled a key with the built-in administrator role, and an
    administrator-class key at aal 1 under admin_min_aal 2. Now a built-in administrator key is the built-in
    administrator's alone, and an administrator-class key needs admin_min_aal."""
    owner, w = _world(pg_role_conn)
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('allperm', 'All', false, false)")
            cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) "
                        "SELECT 'allperm', scope, name, level FROM policy.role_grant WHERE role_id = 'administrator'")
            uid = _seed_user(cur, "allp", "allperm")
            all1 = _seed_session(cur, uid, aal=1)
            all2 = _seed_session(cur, uid, aal=2)
            ids = {}
            for name, role in (("sa-admin", "administrator"), ("sa-adm-class", "peer_adm")):
                cur.execute(
                    "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                    "VALUES (%s, %s, %s, %s, 'usr', %s) RETURNING id",
                    (name, secrets.token_bytes(32), role, w["admin"], future),
                )
                ids[name] = cur.fetchone()[0]
    svc = pg_role_conn("sw_service_w")
    dis = "SELECT api.sa_disable(%s, 'test')"
    assert _as(svc, all2, dis, (ids["sa-admin"],))[0] == "42501"
    assert _as(svc, all1, dis, (ids["sa-adm-class"],))[0] == "42501"          # admin_min_aal is 2
    assert _as(svc, all2, dis, (ids["sa-adm-class"],))[0] == ""
    assert _as(svc, w["a2"], dis, (ids["sa-admin"],))[0] == ""


def test_a_direct_session_delete_follows_the_revoke_rule_not_reading_rights(pg_role_conn):
    """Before: the sw_api DELETE policy on auth.session admitted every row the caller could read (ctx.visible_users), so
    a direct delete inside an api function bypassed api.session_revoke's rule. Now it admits the built-in administrator,
    the account's own sessions, accounts the caller may manage, and the tasks (sign-in's back-channel logout among
    them); reading still sees the rows."""
    owner, w = _world(pg_role_conn)
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "ro_mgr", {"spools.inventory": 2, "enterprise.users": 1})
            ro = _seed_session(cur, _seed_user(cur, "ro_mgr", "ro_mgr"), aal=2)
            peer_tok = _seed_session(cur, w["peer"])
    peer_sid = _sid(owner, peer_tok)
    su = pg_role_conn("postgres")

    def direct(tok: bytes | None, task: str | None = None) -> tuple[int, int]:
        """(rows the sw_api role sees, rows it deletes) for the peer's session, in `tok`'s user context or a task."""
        with su.transaction():
            with su.cursor() as cur:
                cur.execute("SET LOCAL ROLE sw_service_w")
                if task:
                    cur.execute("SELECT ctx.begin_task(%s)", (task,))
                else:
                    cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
                assert cur.fetchone()[0]
                cur.execute("SET LOCAL ROLE sw_api")
                cur.execute("SELECT count(*) FROM auth.session WHERE id = %s", (peer_sid,))
                seen = cur.fetchone()[0]
                cur.execute("DELETE FROM auth.session WHERE id = %s", (peer_sid,))
                deleted = cur.rowcount
                raise _Rollback((seen, deleted))

    def run(*args) -> tuple[int, int]:
        try:
            direct(*args)
        except _Rollback as r:
            return r.args[0]
        raise AssertionError("unreachable")

    assert run(ro) == (1, 0)                    # reads the session, may not delete it
    assert run(w["d1"]) == (1, 0)               # below admin_min_aal
    assert run(w["d2"]) == (1, 1)               # may manage the peer
    # a task context names the process of its login role: this test's superuser session stands in for the service
    with su.transaction():
        su.execute("UPDATE ops.process_role SET role = 'postgres' WHERE process = 'service_w'")
    assert run(None, "signin") == (1, 1)        # the sign-in task (back-channel logout) keeps its delete
    assert run(w["a2"]) == (1, 1)


class _Rollback(Exception):
    pass


def test_ones_own_lockout_counters_stay_and_ones_own_revoke_all_is_recorded_for_every_role(pg_role_conn):
    """Before: the built-in administrator could clear its own lockout counters through api.attempt_clear, and a
    delegated role could not record its own revoke-all through api.revocation_note. Now attempt_clear refuses the
    caller's own account (keys or a prefix reaching them) for every role, and revocation_note accepts the caller's own
    account for every role; other accounts follow the rules as before."""
    owner, w = _world(pg_role_conn)
    admin = w["admin"]
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s), (%s), (%s)",
                        (f"acct:{admin}", admin, f"adm_fail:{admin}:10.0.0.1"))
    svc = pg_role_conn("sw_service_w")
    clear = "SELECT api.attempt_clear(%s::text[], %s::text[])"
    for keys, prefixes in (([f"acct:{admin}"], []), ([admin], []), ([], [f"adm_fail:{admin}:"]),
                           ([], ["acct:usr_"]), ([], [f"adm_fail:{admin}:10."])):
        assert _as(svc, w["a2"], clear, (keys, prefixes))[0] == "42501", (keys, prefixes)
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT count(*) FROM auth.attempt_counter WHERE key LIKE %s", (f"%{admin}%",))
            assert cur.fetchone()[0] == 3
    peer = w["peer"]
    assert _as(svc, w["a2"], clear, ([f"acct:{peer}"], [f"adm_fail:{peer}:"]))[0] == ""   # another account: as before

    note = "SELECT api.revocation_note(%s)"
    assert _as(svc, w["d1"], note, (w["wide"],))[0] == "42501"         # another account it may not manage
    # last: each note ends the noting account's own sessions
    assert _as(svc, w["a2"], note, (admin,))[0] == ""
    assert _as(svc, w["d1"], note, (w["deleg"],))[0] == ""             # its own revoke-all
