"""Database tests for the one assurance-floor rule (W-04): ctx._floor_ok_p gives every shared vector's expected answer
for real contexts of each kind, and its callers (ctx.has, ctx.is_admin) apply it."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from floor_vectors import VECTORS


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


def _seed_policy(cur, *, device_roles: dict[str, str] | None = None, **over) -> int:
    vals = {"manager_min_aal": 1, "auditor_min_aal": 1, "admin_min_aal": 1, "step_up_directory_exempt": False,
            "step_up_service_accounts_exempt": True, "admins_local_only": False}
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
    ver = int(cur.fetchone()[0])
    for kind, role_id in (device_roles or {}).items():
        cur.execute("INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)", (ver, kind, role_id))
    return ver


def _seed_role(cur, role_id: str, functions: dict[str, int]) -> None:
    cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, false)", (role_id, role_id))
    for fn, lvl in functions.items():
        cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, 'function', %s, %s)",
                    (role_id, fn, lvl))


def _seed_user(cur, username: str, role_id: str, *, ldap: bool = False) -> str:
    if ldap:
        cur.execute(
            "INSERT INTO identity.app_user (username, source, issuer, subject, role_id) "
            "VALUES (%s, 'ldap', 'ldap:dir.example.test', %s, %s) RETURNING id",
            (username, f"uid={username},dc=example,dc=test", role_id),
        )
    else:
        cur.execute("INSERT INTO identity.app_user (username, source, role_id) VALUES (%s, 'local', %s) RETURNING id",
                    (username, role_id))
    return str(cur.fetchone()[0])


def _seed_session(cur, user_id: str, *, aal: int, ldap: bool = False) -> bytes:
    """A browser session stored as session_mint stores it (sha256 of the presented hash); returns the presented hash."""
    presented = secrets.token_bytes(32)
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
        "VALUES (%s, %s, 'browser', 'web', %s, %s, %s, false, %s, %s, %s, 1800, 0)",
        (_sha256(presented), user_id, "ldap" if ldap else "local", ["pwd"] if aal < 2 else ["pwd", "otp"], aal,
         now, now + timedelta(hours=1), now + timedelta(hours=8)),
    )
    return presented


def _seed_service_account(cur, name: str, role_id: str, owner_id: str | None) -> bytes:
    presented = secrets.token_bytes(32)
    cur.execute(
        "INSERT INTO identity.service_account (name, token_hash, role_id, owner_id, created_by, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, now() + interval '30 days')",
        (name, _sha256(presented), role_id, owner_id, "usr" if owner_id else "cli"),
    )
    return presented


def _capture(conn, opener: str, params: tuple) -> tuple[str, list[str]]:
    """Open a context with `opener` on `conn` and return (ctx.kind(), the verified context as an array)."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(opener, params)
            row = cur.fetchone()
            assert row is not None and row[0] not in (None, False), opener
            cur.execute("SELECT ctx.kind(), string_to_array(current_setting('app.ctx', true), '|')")
            kind, arr = cur.fetchone()
    assert kind is not None
    return str(kind), list(arr)


def _world(pg_role_conn) -> dict:
    owner = pg_role_conn("sw_owner")
    grant = secrets.token_bytes(32)
    toks: dict = {}
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, device_roles={"station_role": "device-station"})
            for aal in (1, 2, 3):
                toks[("user", aal, False)] = _seed_session(cur, _seed_user(cur, f"u{aal}", "operator"), aal=aal)
            toks[("user", 1, True)] = _seed_session(cur, _seed_user(cur, "dir1", "operator", ldap=True), aal=1,
                                                    ldap=True)
            sa_owner = _seed_user(cur, "sa_owner", "operator")
            toks["service_account"] = _seed_service_account(cur, "sa-floor", "operator", sa_owner)
            now = datetime.now(timezone.utc)
            cur.execute("INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
                        "VALUES (%s, 'hub', true, %s, %s)", (_sha256(grant), now, now + timedelta(seconds=55)))

    svc_r = pg_role_conn("sw_service_r")
    ctxs: dict = {}
    for key, tok in toks.items():
        if key == "service_account":
            ctxs[key] = _capture(svc_r, "SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)", (tok,))
        else:
            ctxs[key] = _capture(svc_r, "SELECT user_id FROM ctx.begin_user(%s)", (tok,))
    ctxs["device"] = _capture(svc_r, "SELECT ctx.begin_device(%s)", ("station_role",))
    ctxs["setup_code_admin"] = _capture(svc_r, "SELECT ctx.begin_setup_code(%s, 'hub')", (grant,))
    ctxs["task"] = _capture(svc_r, "SELECT ctx.begin_task(%s)", ("siem",))
    return {"owner": owner, "ctxs": ctxs}


def _ctx_for(ctxs: dict, row: dict) -> list[str]:
    kind = row["kind"]
    if kind == "user":
        aal = row["aal"]
        # the LDAP rows are aal-1 password sessions
        got_kind, arr = ctxs[("user", aal, bool(row["ldap"]))]
    else:
        got_kind, arr = ctxs[kind]
    assert got_kind == {"setup_code_admin": "setup_code"}.get(kind, kind)
    return arr


def test_floor_ok_p_gives_every_shared_vector_its_expected_answer(pg_role_conn, su):
    w = _world(pg_role_conn)
    failures = []
    for i, row in enumerate(VECTORS):
        pol = row["policy"]
        with w["owner"].transaction():
            with w["owner"].cursor() as cur:
                _seed_policy(cur, manager_min_aal=pol["manager_min_aal"], auditor_min_aal=pol["auditor_min_aal"],
                             admin_min_aal=pol["admin_min_aal"], step_up_directory_exempt=pol["directory_exempt"],
                             step_up_service_accounts_exempt=pol["sa_exempt"])
        got = su.execute("SELECT ctx._floor_ok_p(%s::text[], %s, %s)",
                         (_ctx_for(w["ctxs"], row), row["floor"], row["target_admin"])).fetchone()[0]
        if got is not row["expected"]:
            failures.append((i, row, got))
    assert failures == []


def test_floor_ok_p_fails_closed_on_an_unknown_floor_a_missing_context_and_a_plain_setup_code(pg_role_conn, su):
    w = _world(pg_role_conn)
    _kind, user3 = w["ctxs"][("user", 3, False)]
    q = "SELECT ctx._floor_ok_p(%s::text[], %s, %s)"
    assert su.execute(q, (user3, "manager", False)).fetchone()[0] is True
    assert su.execute(q, (user3, "everything", False)).fetchone()[0] is False
    assert su.execute(q, (user3, None, False)).fetchone()[0] is False
    assert su.execute(q, (None, "none", False)).fetchone()[0] is False
    plain = list(w["ctxs"]["setup_code_admin"][1])
    plain[7] = "0"                                            # a setup-code grant without admin level
    assert su.execute(q, (plain, "manager", False)).fetchone()[0] is False
    assert su.execute(q, (plain, "none", False)).fetchone()[0] is True
    # 'manage' takes admin_min_aal whatever the target's class, an unknown class included
    with w["owner"].transaction():
        with w["owner"].cursor() as cur:
            _seed_policy(cur, manager_min_aal=1, admin_min_aal=3)
    _kind, user2 = w["ctxs"][("user", 2, False)]
    assert su.execute(q, (user2, "manage", False)).fetchone()[0] is False
    assert su.execute(q, (user2, "manage", None)).fetchone()[0] is False
    assert su.execute(q, (user3, "manage", None)).fetchone()[0] is True


def test_ctx_has_puts_the_administrator_floor_on_writes_to_administrator_class_functions_only(pg_role_conn, su):
    """A role with RW on an administrator-class function below admin_min_aal cannot write it through ctx.has; its
    reads, and its writes on everyday functions, still pass."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, manager_min_aal=2, admin_min_aal=2)
            _seed_role(cur, "logs_rw", {"system.logs": 2, "devices.paired": 2, "spools.inventory": 2})
            uid = _seed_user(cur, "logs", "logs_rw")
            tok1 = _seed_session(cur, uid, aal=1)
            tok2 = _seed_session(cur, uid, aal=2)

    svc_r = pg_role_conn("sw_service_r")
    q = ("SELECT ctx.has('system.logs', 2::smallint), ctx.has('devices.paired', 2::smallint), "
         "       ctx.has('system.logs', 1::smallint), ctx.has('devices.paired', 1::smallint), "
         "       ctx.has('spools.inventory', 2::smallint)")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok1,))
            assert cur.fetchone() == (uid,)
            cur.execute(q)
            assert cur.fetchone() == (False, False, True, True, True)
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok2,))
            assert cur.fetchone() == (uid,)
            cur.execute(q)
            assert cur.fetchone() == (True, True, True, True, True)


def test_a_service_account_holding_the_administrator_role_is_never_administrator_level(pg_role_conn, su):
    """ctx.is_admin for a key holding the built-in administrator role: false whatever admin_min_aal and
    step_up.service_accounts_exempt say."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=3)
            boss = _seed_user(cur, "boss", "administrator")
            tok = _seed_service_account(cur, "sa-admin", "administrator", boss)

    svc_r = pg_role_conn("sw_service_r")

    def is_admin() -> bool:
        with svc_r.transaction():
            with svc_r.cursor() as cur:
                cur.execute("SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)", (tok,))
                assert cur.fetchone() is not None
                cur.execute("SELECT ctx.is_admin(), ctx.session_id()")
                admin, session_id = cur.fetchone()
                assert session_id is None                      # the key's id is never handed out as a session
                return bool(admin)

    assert is_admin() is False
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=3, step_up_service_accounts_exempt=False)
    assert is_admin() is False
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, admin_min_aal=1, step_up_service_accounts_exempt=False)
    assert is_admin() is False
