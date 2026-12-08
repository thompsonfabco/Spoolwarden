"""Database tests for the own-account rule on tier keys and shared directory-entry keys (RG-015, RG-016), the tie of a
sign-in task's counter and delay clears to a fresh session (RG-020), the root-only maintenance powers
(ctx.is_root_task, RG-049), and a key forced to the administrator role (RG-050)."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


def _hex32(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()[:32]


def _seed_policy(cur) -> None:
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
        "  1800, 28800, 86400, 604800, 86400, 604800, 10, 1, 1, 400"
        ")",
        (doc, _sha256(doc)),
    )


def _seed_user(cur, username: str, role_id: str, *, subject: str | None = None) -> str:
    if subject is None:
        cur.execute("INSERT INTO identity.app_user (username, source, role_id) VALUES (%s, 'local', %s) RETURNING id",
                    (username, role_id))
    else:
        cur.execute(
            "INSERT INTO identity.app_user (username, source, issuer, subject, role_id) "
            "VALUES (%s, 'ldap', 'ldap://dir.example.test', %s, %s) RETURNING id",
            (username, subject, role_id),
        )
    return str(cur.fetchone()[0])


def _seed_session(cur, user_id: str, *, method: str = "local", created_ago_s: int = 0,
                  auth_time: datetime | None = None) -> tuple[bytes, str]:
    """A browser session stored as session_mint stores it; returns (presented hash, session id)."""
    presented = secrets.token_bytes(32)
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, created_at, expires_at, abs_expires_at, idle_s, sliding_s) "
        "VALUES (%s, %s, 'browser', 'web', %s, %s, 1, false, %s, %s, %s, %s, 1800, 0) RETURNING id",
        (_sha256(presented), user_id, method, ["pwd"], auth_time or now, now - timedelta(seconds=created_ago_s),
         now + timedelta(hours=1), now + timedelta(hours=8)),
    )
    return presented, str(cur.fetchone()[0])


def _as_user(conn, tok: bytes, stmt: str, params=()) -> tuple[str, object]:
    """In `tok`'s user context on `conn`: ('', first column) when `stmt` runs, (SQLSTATE, None) when refused."""
    return _in(conn, "SELECT user_id FROM ctx.begin_user(%s)", (tok,), stmt, params)


def _as_key(conn, tok: bytes, stmt: str, params=()) -> tuple[str, object]:
    return _in(conn, "SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)", (tok,), stmt, params)


def _in_task(conn, task: str, stmt: str, params=()) -> tuple[str, object]:
    return _in(conn, "SELECT ctx.begin_task(%s)", (task,), stmt, params)


def _in(conn, opener: str, oparams, stmt: str, params) -> tuple[str, object]:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(opener, oparams)
            row = cur.fetchone()
            assert row is not None and row[0] not in (None, False)
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
                    row = cur.fetchone() if cur.description else None
                    return "", (row[0] if row else None)
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?"), None


def _count(owner, sql: str, params=()) -> int:
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(sql, params)
            return int(cur.fetchone()[0])


# ---------------------------------------------------------------- RG-015, RG-016: own tier keys and shared dn: keys


def test_rg015_builtin_admin_clears_its_own_tier_counters(pg_role_conn):
    """Before: api.attempt_clear compared only exact own keys and prefixes of them, so the prefix `<id>|` and a full
    adm_fail: key of the caller's own account went through, and api.account_unlock's administrator branch cleared any
    key it was handed, the caller's own tiers included. Now every tier of an own key (<key>|...) and every own
    adm_fail: counter is refused, on both functions."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            boss = _seed_user(cur, "boss", "administrator")
            boss_tok, _ = _seed_session(cur, boss)
            other = _seed_user(cur, "other", "operator")
            own = [f"{boss}|net:0123456789abcdef", f"{boss}|net:a:0123456789abcdef", f"{boss}|ceil:known",
                   f"acct:{boss}|net:0123456789abcdef", f"adm_fail:{boss}:10.0.0.0/24"]
            for k in own + [f"{other}|net:0123456789abcdef", f"adm_fail:{other}:10.0.0.0/24"]:
                cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", (k,))
    svc = pg_role_conn("sw_service_w")
    clear = "SELECT api.attempt_clear(%s::text[], %s::text[])"
    unlock = "SELECT api.account_unlock(%s, %s::text[])"
    for keys, prefixes in (([], [f"{boss}|"]), ([], [f"{boss}|net:"]), ([], [f"acct:{boss}|"]),
                           ([f"{boss}|ceil:known"], []), ([f"{boss}|net:a:0123456789abcdef"], []),
                           ([f"adm_fail:{boss}:10.0.0.0/24"], [])):
        assert _as_user(svc, boss_tok, clear, (keys, prefixes))[0] == "42501", (keys, prefixes)
    for keys in ([f"{boss}|ceil:known"], [f"adm_fail:{boss}:10.0.0.0/24"], [f"acct:{boss}|net:0123456789abcdef"]):
        assert _as_user(svc, boss_tok, unlock, (other, keys))[0] == "42501", keys
    assert _count(owner, "SELECT count(*) FROM auth.attempt_counter WHERE key = ANY (%s)", (own,)) == len(own)
    # another account's tiers stay the built-in administrator's to clear, as before
    assert _as_user(svc, boss_tok, clear, ([], [f"{other}|", f"adm_fail:{other}:"])) == ("", 2)


def test_rg016_the_dn_key_stays_the_callers_own_when_another_directory_subject_folds_to_it(pg_role_conn):
    """Before: api._account_own_keys dropped the dn: key when another directory account's subject folded to the same
    value, and the own-account checks reused that list, so the caller's own dn: counter and its delay markers were
    clearable. Now the caller's own list keeps the dn: key whatever other accounts hold."""
    owner = pg_role_conn("sw_owner")
    subject = "CN=Boss,DC=example,DC=test"
    dn_key = "dn:" + _hex32(subject.lower())
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            boss = _seed_user(cur, "boss", "administrator", subject=subject)
            boss_tok, _ = _seed_session(cur, boss, method="ldap")
            _seed_user(cur, "boss-alias", "operator", subject=subject.lower())     # folds to the same entry key
            cur.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s), (%s)",
                        (dn_key, dn_key + "|net:a:0123456789abcdef"))
            cur.execute("INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour')",
                        (f"delay:{dn_key}|net:a:0123456789abcdef",))
    svc = pg_role_conn("sw_service_w")
    assert _as_user(svc, boss_tok, "SELECT ctx.is_builtin_admin()") == ("", True)
    for keys, prefixes in (([dn_key], []), ([dn_key + "|net:a:0123456789abcdef"], []), ([], [dn_key + "|"])):
        assert _as_user(svc, boss_tok, "SELECT api.attempt_clear(%s::text[], %s::text[])",
                        (keys, prefixes))[0] == "42501", (keys, prefixes)
    assert _as_user(svc, boss_tok, "SELECT api.marker_delete_prefix(%s)", (f"delay:{dn_key}|",))[0] == "42501"
    assert _count(owner, "SELECT count(*) FROM auth.attempt_counter WHERE starts_with(key, %s)", (dn_key,)) == 2
    assert _count(owner, "SELECT count(*) FROM auth.network_marker WHERE starts_with(key, %s)",
                  (f"delay:{dn_key}|",)) == 1


# ---------------------------------------------------------------- RG-020: sign-in clears need a fresh session


def test_rg020_signin_clears_nothing_without_a_fresh_session_of_that_account(pg_role_conn):
    """Before: task signin's attempt_refund(r, true) dropped every try of the key, and the two delay clears removed
    their marker, for any account, with no sign-in behind them. Now they need a session of that account minted within
    120 s (for the refund: signed in at or after the reservation); otherwise the refund returns only its own
    reservation and the delay clears remove nothing."""
    owner = pg_role_conn("sw_owner")
    addr_marker = "delay:acct:{}|net:a:0123456789abcdef"
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "alice", "operator")
            cur.execute("INSERT INTO auth.network_marker (key, until) VALUES "
                        "(%s, now() + interval '1 hour'), (%s, now() + interval '1 hour')",
                        (f"adm_delay:{uid}:10.0.0.1|", addr_marker.format(uid)))
    svc = pg_role_conn("sw_service_w")
    key = f"acct:{uid}"

    def reserve() -> str:
        st, res = _in_task(svc, "signin", "SELECT reservation FROM api.attempt_reserve(%s, 600, 100)", (key,))
        assert st == "" and res is not None
        return str(res)

    def tries() -> int:
        return _count(owner, "SELECT count(*) FROM auth.attempt WHERE key = %s", (key,))

    def clears() -> tuple:
        return (_in_task(svc, "signin", "SELECT api.signin_admin_delay_clear(%s, '10.0.0.1')", (uid,)),
                _in_task(svc, "signin", "SELECT api.signin_address_delay_clear(%s)", (addr_marker.format(uid),)))

    reserve()
    second = reserve()
    # no session at all: only the reservation itself goes back
    assert _in_task(svc, "signin", "SELECT api.attempt_refund(%s::uuid, true)", (second,))[0] == ""
    assert tries() == 1
    assert clears() == (("", 0), ("", 0))
    # a session minted 200 s ago, or one signed in before the reservation, is no success of this try
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_session(cur, uid, created_ago_s=200)
            _seed_session(cur, uid, auth_time=datetime.now(timezone.utc) - timedelta(hours=1))
    third = reserve()
    assert _in_task(svc, "signin", "SELECT api.attempt_refund(%s::uuid, true)", (third,))[0] == ""
    assert tries() == 1
    assert _count(owner, "SELECT count(*) FROM auth.network_marker WHERE key = ANY (%s)",
                  ([f"adm_delay:{uid}:10.0.0.1|", addr_marker.format(uid)],)) == 2
    # another account's fresh session clears nothing of this one
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_session(cur, _seed_user(cur, "mallory", "operator"))
    fourth = reserve()
    assert _in_task(svc, "signin", "SELECT api.attempt_refund(%s::uuid, true)", (fourth,))[0] == ""
    assert tries() == 1
    # the account's own sign-in, minted after the reservation: the key's tries and both delays go
    fifth = reserve()
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_session(cur, uid)
    assert _in_task(svc, "signin", "SELECT api.attempt_refund(%s::uuid, true)", (fifth,))[0] == ""
    assert tries() == 0
    assert clears() == (("", 1), ("", 1))


# ---------------------------------------------------------------- RG-049: root-only maintenance powers


def test_rg049_the_services_maintenance_task_never_revokes_all_deletes_by_prefix_or_disables_an_ownerless_key(
        pg_role_conn):
    """Before: any task maintenance, the service's included, could note '*' (and so end every session), delete
    markers by any prefix and disable an ownerless command-line key. Now those are the helper's maintenance
    (ctx.is_root_task) or the built-in administrator's; the service keeps its per-account and per-session powers."""
    owner = pg_role_conn("sw_owner")
    future = datetime.now(timezone.utc) + timedelta(days=1)
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "alice", "operator")
            _, sid = _seed_session(cur, uid)
            _seed_session(cur, uid)
            cur.execute("INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour'), "
                        "(%s, now() + interval '1 hour')", (f"known:{uid}|net:0123456789abcdef", "known:x|y"))
            cur.execute(
                "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                "VALUES ('cli-key', %s, 'operator', NULL, 'cli', %s) RETURNING id",
                (secrets.token_bytes(32), future),
            )
            cli_key = cur.fetchone()[0]
    svc = pg_role_conn("sw_service_w")
    assert _in_task(svc, "maintenance", "SELECT api.revocation_note('*')")[0] == "42501"
    assert _in_task(svc, "maintenance", "SELECT api.marker_delete_prefix('known:')")[0] == "42501"
    assert _in_task(svc, "maintenance", "SELECT api.sa_disable(%s, 'test')", (cli_key,))[0] == "42501"
    assert _in_task(svc, "maintenance", "SELECT ctx.is_root_task()") == ("", False)
    assert _count(owner, "SELECT count(*) FROM auth.session_revocation WHERE subject = '*'") == 0
    assert _count(owner, "SELECT count(*) FROM auth.network_marker WHERE starts_with(key, 'known:')") == 2
    assert _count(owner, "SELECT count(*) FROM identity.service_account_disable") == 0
    # what the service's maintenance keeps: one session, one account's sessions, its note and its markers
    assert _in_task(svc, "maintenance", "SELECT api.session_revoke(%s)", (sid,)) == ("", True)
    assert _in_task(svc, "maintenance", "SELECT api.revocation_note(%s)", (uid,))[0] == ""
    assert _in_task(svc, "maintenance", "SELECT api.account_markers_clear(%s)", (uid,)) == ("", 1)
    assert _in_task(svc, "maintenance", "SELECT api.session_revoke_user(%s, NULL)", (uid,)) == ("", 1)

    # the helper's maintenance is the root task, and does all three
    for role in ("sw_helper_r", "sw_helper_w"):
        assert _in_task(pg_role_conn(role), "maintenance", "SELECT ctx.is_root_task()") == ("", True), role
    helper = pg_role_conn("sw_helper_w")
    for stmt, params in (
        ("INSERT INTO auth.session_revocation (subject, at) VALUES ('*', statement_timestamp()) "
         "ON CONFLICT (subject) DO UPDATE SET at = EXCLUDED.at", ()),
        ("DELETE FROM auth.network_marker WHERE starts_with(key, 'known:')", ()),
        ("INSERT INTO identity.service_account_disable (service_account_id, reason, at) "
         "VALUES (%s, 'test', statement_timestamp())", (cli_key,)),
    ):
        assert _in_task(helper, "maintenance", stmt, params)[0] == "", stmt
    assert _count(owner, "SELECT count(*) FROM auth.session_revocation WHERE subject = '*'") == 1
    assert _count(owner, "SELECT count(*) FROM auth.network_marker WHERE starts_with(key, 'known:')") == 0
    assert _count(owner, "SELECT count(*) FROM identity.service_account_disable") == 1


# ---------------------------------------------------------------- RG-050: a key forced to administrator


def test_rg050_a_key_forced_to_the_administrator_role_is_no_builtin_administrator(pg_role_conn):
    """A key whose row was set to the administrator role directly in the database (past the helper's refusal) is no
    built-in administrator: ctx.is_builtin_admin and ctx.is_admin are false, it reads no v_admin rows, and it may not
    note '*'."""
    owner = pg_role_conn("sw_owner")
    key_tok = secrets.token_bytes(32)
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            boss = _seed_user(cur, "boss", "administrator")
            _seed_session(cur, boss)
            _seed_session(cur, _seed_user(cur, "other", "operator"))
            cur.execute(
                "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
                "VALUES ('forced', %s, 'operator', %s, 'usr', now() + interval '30 days') RETURNING id",
                (_sha256(key_tok), boss),
            )
            sa_id = cur.fetchone()[0]
            cur.execute("UPDATE identity.service_account SET role_id = 'administrator' WHERE id = %s", (sa_id,))
    for role in ("sw_service_r", "sw_service_w"):
        conn = pg_role_conn(role)
        assert _as_key(conn, key_tok, "SELECT ctx.is_builtin_admin()") == ("", False), role
        assert _as_key(conn, key_tok, "SELECT ctx.is_admin()") == ("", False), role
    reader = pg_role_conn("sw_service_r")
    for view in ("v_admin.app_user", "v_admin.session"):
        assert _as_key(reader, key_tok, f"SELECT count(*) FROM {view}") == ("", 0), view
    assert _as_key(pg_role_conn("sw_service_w"), key_tok, "SELECT api.revocation_note('*')")[0] == "42501"
    assert _count(owner, "SELECT count(*) FROM auth.session_revocation WHERE subject = '*'") == 0
