"""Database tests for the grants and context checks around sign-in: catalogue functions closed to login roles, the
manager scopes and tiers the context reaches, the transaction binding of the context MAC, the RLS gate's policy
completeness, the auditor floor, and stored token hashes that open nothing."""

from __future__ import annotations

import base64
import hashlib
import secrets
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import sw_pg
import pytest

from spoolwarden.enterprise.store import remote, render
from spoolwarden.enterprise.store import repos

_STORE_DIR = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store"
_LOGIN_ROLES = ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_backup", "sw_owner")
_DEVICE_KINDS = ("legacy_role", "web_role", "intake_role", "station_role", "cli_role", "ha_role", "reader_role")


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


def _seed_policy(
    cur,
    *,
    manager_min_aal: int = 1,
    admin_min_aal: int = 1,
    auditor_min_aal: int = 1,
    device_roles: dict[str, str] | None = None,
) -> int:
    doc = "<enterprise version='1'/>"
    # auditor_min_aal named only when it is not the column's default (1)
    extra_col, extra_val = (", auditor_min_aal", ", %s") if auditor_min_aal != 1 else ("", "")
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "  toggles_on, admins_local_only, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "  manager_min_aal, admin_min_aal, audit_keep_days" + extra_col +
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, '{}', false, 0, "
        "  1800, 28800, 86400, 604800, 86400, 604800, 10, %s, %s, 400" + extra_val +
        ") RETURNING version",
        (doc, _sha256(doc), manager_min_aal, admin_min_aal, *((auditor_min_aal,) if extra_col else ())),
    )
    ver = int(cur.fetchone()[0])
    for kind, role_id in (device_roles or {}).items():
        cur.execute(
            "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)", (ver, kind, role_id)
        )
    return ver


def _seed_role(cur, role_id: str, functions: dict[str, int], *, device: bool = False) -> None:
    cur.execute(
        "INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, %s)", (role_id, role_id, device)
    )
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
    """A browser session stored the way this database's ctx.begin_user finds it (sha256 of the presented hash where it
    hashes again, the presented hash before that), so a check that fails is the check under test, not the lookup.
    Returns the presented hash. test_a_stored_token_hash_opens_nothing proves the storage rule itself."""
    presented = secrets.token_bytes(32)
    cur.execute("SELECT prosrc LIKE '%%sha256(p_token_hash)%%' FROM pg_catalog.pg_proc WHERE oid = 'ctx.begin_user(bytea)'::regprocedure")
    stored = _sha256(presented) if cur.fetchone()[0] else presented
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
        "VALUES (%s, %s, 'browser', 'web', 'local', %s, %s, false, %s, %s, %s, 1800, 0)",
        (
            stored, user_id, ["pwd", "otp"] if aal >= 2 else ["pwd"], aal,
            now, now + timedelta(hours=1), now + timedelta(hours=8),
        ),
    )
    return presented


def _seed_security_event(cur) -> None:
    now = datetime.now(timezone.utc)
    cur.execute(
        "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
        "  actor_type, actor_id, actor_name, actor_user_id, security, chain_version, prev_hash, hash) "
        "VALUES (900000001, %s, %s, 'auth.login', 'info', 'user', 'usr_x', 'x', 'user', 'usr_x', 'x', 'usr_x', true, 2, %s, %s)",
        (now, now, _sha256("prev"), _sha256("hash")),
    )


def _refused(conn, stmt: str, params=None) -> str:
    """Run `stmt` in a read-write transaction and return the SQLSTATE it was refused with ('' when it ran)."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ WRITE")
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?")
    return ""


# ---------------------------------------------------------------- advisory locks and large objects


def test_login_roles_cannot_hold_the_sign_in_lock_or_write_large_objects(pg_role_conn):
    """The web unit cannot hold the advisory lock auth.session_mint takes for an account (nor any advisory lock), nor
    create large objects; the helper's mint for that account still goes through."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid_admin = _seed_user(cur, "boss", "administrator")
            web_tok = _seed_session(cur, _seed_user(cur, "web_user", "operator"))

    web = pg_role_conn("sw_web_r")
    with web.transaction():
        with web.cursor() as cur:
            cur.execute("SET TRANSACTION READ WRITE")
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (web_tok,))
            assert cur.fetchone() is not None
            with pytest.raises(Exception) as exc_info:
                with web.transaction():
                    cur.execute(
                        "SELECT pg_catalog.pg_advisory_lock(hashtextextended('sw.session_mint:' || %s, 0))",
                        (uid_admin,),
                    )
            assert getattr(exc_info.value, "sqlstate", "") == "42501"

    session_level = (
        "SELECT pg_catalog.pg_advisory_lock(1)",
        "SELECT pg_catalog.pg_advisory_lock_shared(1)",
        "SELECT pg_catalog.pg_try_advisory_lock(1)",
        "SELECT pg_catalog.pg_advisory_lock(1, 2)",
        "SELECT pg_catalog.pg_try_advisory_xact_lock(1)",
        "SELECT pg_catalog.pg_advisory_xact_lock_shared(1)",
        "SELECT pg_catalog.pg_advisory_unlock_all()",
        "SELECT pg_catalog.lo_from_bytea(0, '\\x00'::bytea)",
        "SELECT pg_catalog.lo_create(0)",
        "SELECT pg_catalog.lo_creat(-1)",
    )
    for role in _LOGIN_ROLES:
        conn = owner if role == "sw_owner" else pg_role_conn(role)
        for stmt in session_level:
            assert _refused(conn, stmt) == "42501", f"{role}: {stmt}"
        xact = _refused(conn, "SELECT pg_catalog.pg_advisory_xact_lock(1::bigint)")
        allowed = role in ("sw_helper_w", "sw_owner")     # the login roles that update accounts (remote.XACT_LOCK_ROLE_KEYS)
        assert xact == ("" if allowed else "42501"), f"{role}: pg_advisory_xact_lock(bigint) -> {xact!r}"

    # the helper's mint takes the transaction-scoped lock as sw_mint and returns a session
    helper = pg_role_conn("sw_helper_w")
    with helper.transaction():
        with helper.cursor() as cur:
            cur.execute(
                "SELECT auth.session_mint(%s, %s, 'browser', 'web', 'local', ARRAY['pwd'], 1::smallint, false, "
                "now(), '', NULL, '', '', '', '')",
                (uid_admin, secrets.token_bytes(32)),
            )
            assert str(cur.fetchone()[0]).startswith("ses_")


def test_rls_gate_refuses_a_login_role_or_public_holding_a_lock_function(pg_role_conn):
    from spoolwarden.enterprise.store import errors as store_errors
    owner = pg_role_conn("sw_owner")
    render.check_rls_gate(owner)
    owner.commit()
    su = pg_role_conn("postgres", autocommit=True)
    for grantee, label in (("PUBLIC", "PUBLIC"), ("sw_web_r", "sw_web_r")):
        su.execute(f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_lock(bigint) TO {grantee}")
        try:
            with pytest.raises(store_errors.RoleCheckError, match=f"{label} may execute pg_advisory_lock"):
                render.check_rls_gate(owner)
            owner.rollback()
        finally:
            su.execute(f"REVOKE EXECUTE ON FUNCTION pg_catalog.pg_advisory_lock(bigint) FROM {grantee}")
    render.check_rls_gate(owner)


def test_bootstrap_carries_the_rendered_catalogue_grants():
    text = (_STORE_DIR / "bootstrap.sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    block = "\\connect spoolwarden\n" + "\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)) + "\n"
    assert block in text
    assert text.index("CREATE DATABASE spoolwarden") < text.index(block)
    lines = remote.render_catalog_acl({"mint": "m1", "api": "a1", "helper_w": "h1", "owner": "o1"})
    assert lines[-1] == "GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_xact_lock(bigint) TO m1, a1, h1, o1;"
    for name in ("pg_advisory_lock", "pg_try_advisory_xact_lock_shared", "lo_from_bytea", "lo_put"):
        assert f"'{name}'" in "\n".join(lines)


# ---------------------------------------------------------------- manager scopes, tiers and ctx.has


def test_an_undeclared_scope_lists_no_accounts(pg_role_conn):
    """A role holding spools.inventory is no manager of it (no table declares it a manager scope): the web unit and the
    service, in such a user's context, list only that user; a manager of enterprise.users still lists the others."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            _seed_role(cur, "inv_only", {"spools.inventory": 2})
            _seed_role(cur, "user_mgr", {"enterprise.users": 1})
            uid_inv = _seed_user(cur, "inv", "inv_only")
            tok_inv = _seed_session(cur, uid_inv)
            others = {_seed_user(cur, f"other{i}", "operator") for i in range(3)}
            tok_mgr = _seed_session(cur, _seed_user(cur, "mgr", "user_mgr"))

    for role in ("sw_web_r", "sw_service_r"):
        conn = pg_role_conn(role)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_inv,))
                assert cur.fetchone() == (uid_inv,)
                cur.execute("SELECT ctx.visible_users('spools.inventory')")
                assert [r[0] for r in cur.fetchall()] == [uid_inv], role
                cur.execute("SELECT ctx.at_least('manager', 'spools.inventory'), ctx.has('spools.inventory', 1::smallint)")
                assert cur.fetchone() == (False, True), role
                cur.execute("SELECT ctx.begin_user(%s)", (tok_mgr,))
                cur.execute("SELECT ctx.visible_users('enterprise.users')")
                assert others <= {r[0] for r in cur.fetchall()}, role

    with owner.cursor() as cur:
        cur.execute("SELECT name FROM policy.function WHERE manager_scope ORDER BY name")
        assert [r[0] for r in cur.fetchall()] == ["enterprise.users"]
    owner.rollback()


def test_rls_gate_refuses_an_undeclared_or_unmarked_manager_scope(pg_role_conn):
    from spoolwarden.enterprise.store import errors as store_errors
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute("UPDATE policy.function SET manager_scope = true WHERE name = 'spools.inventory'")
        with pytest.raises(store_errors.RoleCheckError, match="undeclared manager scope spools.inventory"):
            render.check_rls_gate(owner)
    owner.rollback()
    with owner.cursor() as cur:
        cur.execute("UPDATE policy.function SET manager_scope = false WHERE name = 'enterprise.users'")
        with pytest.raises(store_errors.RoleCheckError, match="manager scope enterprise.users not marked"):
            render.check_rls_gate(owner)
    owner.rollback()
    # a render puts both back as the manifest declares them
    with owner.cursor() as cur:
        cur.execute("UPDATE policy.function SET manager_scope = (name = 'spools.inventory')")
    render.apply_manifest(owner)
    render.check_rls_gate(owner)
    owner.rollback()


def test_a_device_context_reaches_no_auditor_manager_or_admin_tier_whatever_kind_it_names(pg_role_conn):
    """A device role holding enterprise.audit read gives a device context no auditor tier, under every device kind the
    service may name (the database cannot check the kind; it checks what the context reaches). Users and the siem task
    keep theirs."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "dev_audit", {"enterprise.audit": 1, "enterprise.users": 1}, device=True)
            _seed_role(cur, "aud", {"enterprise.audit": 1})
            _seed_policy(cur, device_roles={k: "dev_audit" for k in _DEVICE_KINDS})
            tok_aud = _seed_session(cur, _seed_user(cur, "auditor1", "aud"))
            _seed_security_event(cur)

    for role in ("sw_service_r", "sw_service_w"):
        conn = pg_role_conn(role)
        with conn.transaction():
            with conn.cursor() as cur:
                for kind in _DEVICE_KINDS:
                    cur.execute("SELECT ctx.begin_device(%s)", (kind,))
                    assert cur.fetchone() == ("dev_audit",)
                    cur.execute(
                        "SELECT ctx.kind(), ctx.at_least('auditor', NULL), "
                        "       ctx.at_least('manager', 'enterprise.users'), ctx.is_admin()"
                    )
                    assert cur.fetchone() == ("device", False, False, False), (role, kind)
                    if role == "sw_service_r":
                        cur.execute("SELECT count(*) FROM v_auditor.event")
                        assert cur.fetchone()[0] == 0, kind

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (tok_aud,))
            cur.execute("SELECT ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == (True,)
            cur.execute("SELECT count(*) FROM v_auditor.event WHERE id = 900000001")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT ctx.begin_task('siem')")
            cur.execute("SELECT ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == (True,)


def test_auditor_floor_keeps_an_aal1_auditor_from_security_events(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "aud", {"enterprise.audit": 1})
            _seed_policy(cur, auditor_min_aal=2)
            uid = _seed_user(cur, "auditor1", "aud")
            tok_aal1 = _seed_session(cur, uid, aal=1)
            tok_aal2 = _seed_session(cur, uid, aal=2)
            uid_adm = _seed_user(cur, "boss", "administrator")
            adm_aal1 = _seed_session(cur, uid_adm, aal=1)
            adm_aal2 = _seed_session(cur, uid_adm, aal=2)
            _seed_security_event(cur)

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            # an administrator is held to the auditor floor too (admin_min_aal is 1 here, so it is an admin at aal 1)
            q = "SELECT ctx.is_admin(), ctx.at_least('auditor', NULL), (SELECT count(*) FROM v_auditor.event)"
            cur.execute("SELECT ctx.begin_user(%s)", (adm_aal1,))
            cur.execute(q)
            assert cur.fetchone() == (True, False, 0)
            cur.execute("SELECT ctx.begin_user(%s)", (adm_aal2,))
            cur.execute(q)
            row = cur.fetchone()
            assert row[:2] == (True, True) and row[2] >= 1
            cur.execute("SELECT aal FROM ctx.begin_user(%s)", (tok_aal1,))
            assert cur.fetchone() == (1,)
            cur.execute("SELECT ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == (False,)
            cur.execute("SELECT count(*) FROM v_auditor.event")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT aal FROM ctx.begin_user(%s)", (tok_aal2,))
            assert cur.fetchone() == (2,)
            cur.execute("SELECT ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == (True,)
            cur.execute("SELECT count(*) FROM v_auditor.event WHERE id = 900000001")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT ctx.begin_task('siem')")      # the SIEM task is exempt from the floor
            cur.execute("SELECT ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == (True,)


def test_ctx_has_honours_the_restricted_flag_and_the_write_floor(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, manager_min_aal=2, admin_min_aal=2)
            _seed_role(cur, "inv_rw", {"spools.inventory": 2, "system.logs": 2})
            uid = _seed_user(cur, "inv", "inv_rw")
            tok_aal1 = _seed_session(cur, uid, aal=1)
            tok_aal2 = _seed_session(cur, uid, aal=2)
            tok_restricted = _seed_session(cur, _seed_user(cur, "inv_mcp", "inv_rw", must_change_password=True), aal=2)

    svc_r = pg_role_conn("sw_service_r")
    q = ("SELECT ctx.has('system.logs', 1::smallint), ctx.has('system.logs', 2::smallint), "
         "       ctx.has('spools.inventory', 2::smallint)")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute(q)
            assert cur.fetchone() == (False, False, False)   # no context
            cur.execute("SELECT ctx.begin_user(%s)", (tok_aal1,))
            cur.execute(q)
            # a write on an administrator-class function needs admin_min_aal; an everyday function has no floor
            assert cur.fetchone() == (True, False, True)
            cur.execute("SELECT ctx.begin_user(%s)", (tok_aal2,))
            cur.execute(q)
            assert cur.fetchone() == (True, True, True)
            cur.execute("SELECT restrictions FROM ctx.begin_user(%s)", (tok_restricted,))
            assert cur.fetchone() == (["change_password"],)
            cur.execute(q)
            assert cur.fetchone() == (False, False, False)   # restricted: no function at all


def test_administrator_reads_follow_the_built_in_role_not_admin_class(pg_role_conn):
    """Administrator reads: ctx.is_admin and v_admin follow the built-in administrator role (or an admin-level setup-code
    context), not admin-class. A role with only system.logs RW (admin-class) reads no other account or session; a
    custom manager of enterprise.users still reads the accounts through v_manager; the built-in administrator and an
    admin-level setup code read everything."""
    owner = pg_role_conn("sw_owner")
    grant = secrets.token_bytes(32)
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            _seed_role(cur, "logs_rw", {"system.logs": 2})
            _seed_role(cur, "user_mgr", {"enterprise.users": 2})
            cur.execute("SELECT admin_class FROM policy.role WHERE id = 'logs_rw'")
            assert cur.fetchone() == (True,)                   # admin-class, yet no administrator reads
            others = {_seed_user(cur, f"other{i}", "operator") for i in range(3)}
            for uid in others:
                _seed_session(cur, uid)
            uid_logs = _seed_user(cur, "logs", "logs_rw")
            tok_logs = _seed_session(cur, uid_logs)
            tok_mgr = _seed_session(cur, _seed_user(cur, "mgr", "user_mgr"))
            uid_adm = _seed_user(cur, "boss", "administrator")
            tok_adm = _seed_session(cur, uid_adm)
            cur.execute(
                "INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
                "VALUES (%s, 'hub', true, now(), now() + interval '45 seconds')",
                (_sha256(grant),),
            )

    def reads(cur):
        cur.execute("SELECT ctx.is_admin()")
        admin = cur.fetchone()[0]
        cur.execute("SELECT id FROM v_admin.app_user")
        adm_users = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT user_id FROM v_admin.session")
        adm_sessions = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT id FROM v_manager.app_user")
        mgr_users = {r[0] for r in cur.fetchall()}
        return admin, adm_users, adm_sessions, mgr_users

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (tok_logs,))
            admin, adm_users, adm_sessions, mgr_users = reads(cur)
            assert (admin, adm_users, adm_sessions, mgr_users) == (False, set(), set(), set())
            cur.execute("SELECT ctx.begin_user(%s)", (tok_mgr,))
            admin, adm_users, adm_sessions, mgr_users = reads(cur)
            assert admin is False and adm_users == set() and adm_sessions == set()
            assert others <= mgr_users and uid_adm not in mgr_users    # delegated user management
            cur.execute("SELECT ctx.begin_user(%s)", (tok_adm,))
            admin, adm_users, adm_sessions, mgr_users = reads(cur)
            assert admin is True and others | {uid_logs, uid_adm} <= adm_users and others <= adm_sessions
            cur.execute("SELECT ctx.begin_setup_code(%s, 'hub')", (grant,))
            admin, adm_users, adm_sessions, mgr_users = reads(cur)
            assert admin is True and others | {uid_logs, uid_adm} <= adm_users and others <= adm_sessions


# ---------------------------------------------------------------- the context MAC is bound to the transaction


def test_a_context_captured_in_one_transaction_yields_no_rows_in_a_later_one(pg_role_conn):
    """The context binding (login role, backend pid, transaction start time in microseconds; no transaction id, so it
    works on a hot standby): the MAC covers exactly those fields, and a context value captured in one transaction and
    set again in a later transaction on the same backend opens nothing and yields no rows (RF-080, accepted)."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "alice", "operator")
            tok = _seed_session(cur, uid)
            cur.execute("SELECT ikey, okey FROM ctx.key")
            ikey, okey = (bytes(v) for v in cur.fetchone())

    def mac(text: str) -> str:
        return hashlib.sha256(okey + hashlib.sha256(ikey + text.encode("utf-8")).digest()).hexdigest()

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
            assert cur.fetchone() == (uid,)
            cur.execute(
                "SELECT current_setting('app.ctx', true), session_user::text, pg_backend_pid()::text, "
                "       ((extract(epoch FROM transaction_timestamp()) * 1000000)::bigint)::text, "
                "       pg_current_xact_id_if_assigned()"
            )
            raw, login, pid, start_us, xid = cur.fetchone()
            parts = raw.split("|")
            assert len(parts) == 13 and parts[9:12] == [login, pid, start_us]
            assert parts[12] == mac("|".join(parts[:12]))
            assert xid is None                                    # opening a context uses no transaction id
            cur.execute("SELECT count(*) FROM v_self.app_user")
            assert cur.fetchone()[0] == 1
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT set_config('app.ctx', %s, true)", (raw,))
            cur.execute("SELECT ctx.kind(), ctx.user_id()")
            assert cur.fetchone() == (None, None)
            cur.execute("SELECT count(*) FROM v_self.app_user")
            assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------- throwaway clusters (the queue bound, a hot standby)


def _throwaway_pg(pg_cluster, slug: str, conf_lines: list[str], *, data_dir: Path | None = None,
                  dirs: list[Path] | None = None):
    """Start a throwaway cluster with pg_cluster's binaries, like sw_pg's own (TCP on Windows, a socket elsewhere, as
    postgres when root). Runs initdb unless `data_dir` is given (a base backup). Returns (PgCluster, dirs to remove)."""
    is_windows = sys.platform.startswith("win")
    data_root = sw_pg.pg_data_root(slug, Path(tempfile.gettempdir())) if is_windows else \
        Path(tempfile.mkdtemp(prefix=f"fkpg-{slug}-"))
    sock = data_root if is_windows else Path(tempfile.mkdtemp(prefix=f"fkpg-{slug}s-"))
    dirs = [*(dirs or []), data_root, sock]
    if pg_cluster.run_as:
        for d in (data_root, sock):
            sw_pg._chown_postgres(d)
    if data_dir is None:
        data_dir = data_root / "pgdata"
        sw_pg._run_pg_cmd(
            [str(sw_pg._exe(pg_cluster.bin_dir, "initdb")), "-D", str(data_dir), "-U", "postgres", "--auth=trust",
             "--no-sync", "-E", "UTF8", "--locale=C"],
            run_as=pg_cluster.run_as, timeout=60, check=True,
        )
    conf = data_dir / "postgresql.conf"
    port = sw_pg._free_port()
    listen = "'127.0.0.1'" if is_windows else "''"
    sockets = "''" if is_windows else f"'{sock.as_posix()}'"
    with conf.open("a", encoding="utf-8") as fh:
        fh.write(chr(10).join(["", f"port = {port}", f"listen_addresses = {listen}",
                               f"unix_socket_directories = {sockets}", "fsync = off", *conf_lines, ""]))
    cl = sw_pg.PgCluster(socket_dir=sock, port=port, bin_dir=pg_cluster.bin_dir, major=pg_cluster.major,
                         log_path=data_root / f"{slug}.log", data_dir=data_dir,
                         host="127.0.0.1" if is_windows else "", run_as=pg_cluster.run_as)
    try:
        return sw_pg._start_on_a_free_port(cl, conf), dirs
    except BaseException:
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)
        raise


def _drop_throwaway(cl, dirs: list[Path]) -> None:
    try:
        cl.stop(mode="immediate", timeout=15)
    finally:
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)


def test_a_context_opens_and_verifies_on_a_hot_standby_and_never_replays(pg_cluster):
    """On a replica: the context binding needs no transaction id, so ctx.begin_user opens a context on a hot standby
    (design 12.5's lagging reads), and a context value captured there and set again in the next transaction on the
    same backend opens nothing and yields no rows (RF-080, accepted)."""
    import psycopg

    from spoolwarden.enterprise.store import render as pg_render

    primary, pdirs = _throwaway_pg(pg_cluster, "prim", [])
    standby = None
    sdirs: list[Path] = []
    try:
        sw_pg._run_pg_cmd(
            [str(sw_pg._exe(pg_cluster.bin_dir, "psql")), "-X", "-v", "ON_ERROR_STOP=1", "-h", primary.connect_host,
             "-p", str(primary.port), "-U", "postgres", "-d", "postgres", "-f",
             str(Path(remote.__file__).with_name("bootstrap.sql"))],
            run_as=pg_cluster.run_as, timeout=120, check=True,
        )
        with psycopg.connect(primary.conninfo(dbname="spoolwarden", user="sw_owner")) as conn:
            pg_render.build_template_db(conn)
            conn.commit()
            with conn.cursor() as cur:
                _seed_policy(cur)
                uid = _seed_user(cur, "replica_reader", "operator")
            conn.commit()
        h1 = secrets.token_bytes(32)
        with psycopg.connect(primary.conninfo(dbname="spoolwarden", user="sw_helper_w")) as conn:
            conn.execute(
                "SELECT auth.session_mint(%s, %s, 'browser', 'web', 'local', ARRAY['pwd'], 1::smallint, false, "
                "now(), '', NULL, '', '', '', '')",
                (uid, h1),
            )
            conn.commit()

        backup_root = sw_pg.pg_data_root("stby", Path(tempfile.gettempdir())) \
            if sys.platform.startswith("win") else Path(tempfile.mkdtemp(prefix="fkpg-stbyd-"))
        sdirs.append(backup_root)
        if pg_cluster.run_as:
            sw_pg._chown_postgres(backup_root)
        sdata = backup_root / "pgdata"
        sw_pg._run_pg_cmd(
            [str(sw_pg._exe(pg_cluster.bin_dir, "pg_basebackup")), "-D", str(sdata), "-h", primary.connect_host,
             "-p", str(primary.port), "-U", "postgres", "-X", "stream", "-R", "--no-sync", "-c", "fast"],
            run_as=pg_cluster.run_as, timeout=120, check=True,
        )
        standby, sdirs = _throwaway_pg(pg_cluster, "stby", ["hot_standby = on"], data_dir=sdata, dirs=sdirs)

        with psycopg.connect(standby.conninfo(dbname="spoolwarden", user="sw_service_r")) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_is_in_recovery()")
                assert cur.fetchone() == (True,)
                cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (h1,))
                assert cur.fetchone() == (uid,)
                cur.execute("SELECT ctx.kind(), ctx.user_id(), current_setting('app.ctx', true)")
                kind, user_id, saved = cur.fetchone()
                assert (kind, user_id) == ("user", uid)
                cur.execute("SELECT count(*) FROM v_self.app_user")
                assert cur.fetchone() == (1,)
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('app.ctx', %s, true)", (saved,))
                cur.execute("SELECT ctx.kind(), ctx.user_id()")
                assert cur.fetchone() == (None, None)
                cur.execute("SELECT count(*) FROM v_self.app_user")
                assert cur.fetchone() == (0,)
            conn.rollback()
    finally:
        if standby is not None:
            _drop_throwaway(standby, sdirs)
        else:
            for d in sdirs:
                shutil.rmtree(d, ignore_errors=True)
        _drop_throwaway(primary, pdirs)


# ---------------------------------------------------------------- the RLS gate checks every generated policy


def test_rls_gate_finds_one_missing_or_one_added_policy(pg_role_conn):
    from psycopg import sql

    owner = pg_role_conn("sw_owner")
    render.check_rls_gate(owner)
    with owner.cursor() as cur:
        cur.execute(
            "SELECT policyname FROM pg_catalog.pg_policies "
            "WHERE schemaname = 'auth' AND tablename = 'session' AND policyname <> 'session_owner' "
            "ORDER BY policyname LIMIT 1"
        )
        victim = cur.fetchone()[0]
    from spoolwarden.enterprise.store import errors as store_errors
    with owner.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_catalog.pg_policies WHERE schemaname = 'auth' AND tablename = 'session'")
        assert cur.fetchone()[0] >= 3
        cur.execute(sql.SQL("DROP POLICY {} ON auth.session").format(sql.Identifier(victim)))
        with pytest.raises(store_errors.RoleCheckError, match=f"missing RLS policy {victim} on auth.session"):
            render.check_rls_gate(owner)
    owner.rollback()
    with owner.cursor() as cur:
        cur.execute("CREATE POLICY rogue_read ON ops.note FOR SELECT TO sw_service_r USING (true)")
        with pytest.raises(store_errors.RoleCheckError, match="unexpected RLS policy rogue_read on ops.note"):
            render.check_rls_gate(owner)
    owner.rollback()
    render.check_rls_gate(owner)


# ---------------------------------------------------------------- role raises and the mint's own refusal


def test_an_owner_or_helper_role_change_ends_the_accounts_sessions(pg_role_conn):
    """identity.trg_user_role_ends_sessions takes the account's mint lock as whoever updates the account: the owner
    (restore's never-wider step) and the helper may change a role or deactivate, and the sessions end. The lock is held
    by exactly the roles that update accounts, and by no read role."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "changing", "operator")
            cur.execute(
                "SELECT r.rolname::text FROM pg_catalog.pg_roles r "
                " WHERE r.rolname LIKE 'sw!_%%' ESCAPE '!' "
                "   AND pg_catalog.has_function_privilege(r.oid, 'pg_catalog.pg_advisory_xact_lock(bigint)', 'EXECUTE') "
                " ORDER BY 1"
            )
            assert [r[0] for r in cur.fetchall()] == ["sw_api", "sw_helper_w", "sw_mint", "sw_owner"]

    def sessions_after(conn, stmt: str) -> int:
        with owner.transaction():
            with owner.cursor() as cur:
                _seed_session(cur, uid)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(stmt, (uid,))
                assert cur.rowcount == 1
        with owner.transaction():
            with owner.cursor() as cur:
                cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (uid,))
                return int(cur.fetchone()[0])

    assert sessions_after(owner, "UPDATE identity.app_user SET role_id = 'viewer' WHERE id = %s") == 0
    helper = pg_role_conn("sw_helper_w")
    assert sessions_after(helper, "UPDATE identity.app_user SET role_id = 'operator' WHERE id = %s") == 0
    assert sessions_after(owner, "UPDATE identity.app_user SET active = false WHERE id = %s") == 0


def test_notify_is_bounded_and_its_function_form_closed(pg_role_conn, pg_cluster, tmp_path):
    """NOTIFY takes no privilege: the cluster configuration bounds its queue (max_notify_queue_pages, PostgreSQL 17+),
    and pg_notify / pg_logical_emit_message are closed to login roles. A listener that never reads fills the bounded
    queue in about 8 MB, then NOTIFY is refused."""
    from spoolwarden.enterprise.store import cluster as pg_conf

    for role in _LOGIN_ROLES:
        conn = pg_role_conn(role)
        assert _refused(conn, "SELECT pg_catalog.pg_notify('c', 'x')") == "42501", role
        assert _refused(conn, "SELECT pg_catalog.pg_logical_emit_message(false, 'p', 'x')") == "42501", role

    assert "max_notify_queue_pages" not in pg_conf.render_cluster_conf(major=16)
    for major in (17, 18):
        assert "max_notify_queue_pages = 1024" in pg_conf.render_cluster_conf(major=major)

    import psycopg

    with psycopg.connect(pg_cluster.conninfo(), autocommit=True) as su:
        known = su.execute("SELECT count(*) FROM pg_catalog.pg_settings WHERE name = 'max_notify_queue_pages'").fetchone()
    if pg_cluster.major < 17:
        assert known == (0,)          # PostgreSQL 16: no such bound exists (the documented residual); nothing to fill
        return
    assert known == (1,)

    # a throwaway cluster with the rendered setting
    since = [f"{k} = {v}" for k, v, first in pg_conf.CLUSTER_CONFIG_SINCE if pg_cluster.major >= first]
    nq, dirs = _throwaway_pg(pg_cluster, "nq", since)
    try:
        listener = psycopg.connect(nq.conninfo(), autocommit=True)
        listener.execute("LISTEN fill")
        listener.autocommit = False
        listener.execute("SELECT 1")                  # stays in a transaction: it never takes a notification
        sender = psycopg.connect(nq.conninfo(), autocommit=True)
        payload = "x" * 7000
        sent = 0
        with pytest.raises(psycopg.Error, match="queue"):
            for sent in range(1, 4001):
                sender.execute(f"NOTIFY fill, '{payload}'")
        assert sent < 2000, sent                      # bounded near 1024 pages of 8 kB, far below the 8 GB default
        listener.close()
        sender.close()
    finally:
        _drop_throwaway(nq, dirs)


def test_role_grant_insert_and_delete_end_sessions_only_on_a_raise(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            cur.execute("INSERT INTO policy.role (id, name) VALUES ('rr', 'rr')")
            cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('rr', 'section', 'spools', 1)")
            uid = _seed_user(cur, "rr_user", "rr")

    def live_after(stmt: str) -> bool:
        with owner.transaction():
            with owner.cursor() as cur:
                cur.execute("DELETE FROM auth.session WHERE user_id = %s", (uid,))
                _seed_session(cur, uid)
                cur.execute(stmt)
                cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (uid,))
                return cur.fetchone()[0] == 1

    ins = "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('rr', 'function', '{}', {})"
    dele = "DELETE FROM policy.role_grant WHERE role_id = 'rr' AND scope = 'function' AND name = '{}'"
    assert live_after(ins.format("spools.inventory", 2)) is False      # 2 above the section's 1: a raise
    assert live_after(ins.format("spools.labels", 1)) is True           # equal to the section: no raise
    assert live_after(ins.format("spools.storage", 0)) is True          # a lowering
    assert live_after(dele.format("spools.storage")) is False           # removing a lowering: back up to 1
    assert live_after(dele.format("spools.inventory")) is True          # removing a raise: down to 1
    assert live_after(
        "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('rr', 'section', 'printers', 1)"
    ) is False                                                           # a new section with a level


def test_session_mint_refuses_a_local_account_outside_the_helper(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "local1", "operator")
    mint = (
        "SELECT auth.session_mint(%s, %s, 'browser', 'web', %s, ARRAY['pwd'], 1::smallint, false, now(), '', NULL, "
        "'', '', '', '')"
    )
    api = pg_role_conn("sw_api")             # as the api functions run it: session user is not the helper
    assert _refused(api, mint, (uid, secrets.token_bytes(32), "local")) == "42501"
    helper = pg_role_conn("sw_helper_w")
    assert _refused(helper, mint, (uid, secrets.token_bytes(32), "ldap")) == "42501"
    assert _refused(helper, mint, (uid, secrets.token_bytes(32), "local")) == ""


# ---------------------------------------------------------------- a stored token hash opens nothing


def test_a_stored_token_hash_opens_nothing(pg_role_conn):
    """Sessions, service accounts, setup-code grants, PKCE codes and the SCIM token are stored as sha256 of the hash
    the kit presents: the presented hash opens, the stored one (what a dump holds) does not."""
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, "local1", "administrator")
            cur.execute(
                "INSERT INTO identity.app_user (username, display_name, email, source, issuer, subject, role_id) "
                "VALUES ('fed1', 'fed1', 'fed1@example.test', 'oidc', 'https://idp.example', 'sub-1', 'operator') "
                "RETURNING id"
            )
            uid_fed = str(cur.fetchone()[0])

    h_ses, h_sa, h_grant, h_scim, h_pkce, h_fed = (secrets.token_bytes(32) for _ in range(6))
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(_sha256(verifier)).rstrip(b"=").decode("ascii")

    helper = pg_role_conn("sw_helper_w")
    with helper.transaction():
        with helper.cursor() as cur:
            tx = SimpleNamespace(cur=cur)
            cur.execute(
                "SELECT auth.session_mint(%s, %s, 'browser', 'web', 'local', ARRAY['pwd'], 1::smallint, false, "
                "now(), '', NULL, '', '', '', '')",
                (uid, h_ses),
            )
            sa = repos.service_accounts.create_account(
                tx, name="ci-bot", token_hash=h_sa, role_id="viewer", owner_id=uid, created_by="cli",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            repos.sessions.code_grant_issue(tx, ref_hash=h_grant, client="127.0.0.1", admin_level=True, ttl_s=60)
            repos.federation.scim_token_set_hash(tx, h_scim)
            repos.sessions.pkce_put_local(
                tx, code_hash=h_pkce, user_id=uid, client_type="android", code_challenge=challenge,
                redirect_uri="spoolwarden://cb", amr=("pwd",), aal=1, phishing_resistant=False,
                auth_time=datetime.now(timezone.utc),
            )

    svc_w = pg_role_conn("sw_service_w")
    with svc_w.transaction():
        with svc_w.cursor() as cur:
            cur.execute("SELECT ctx.begin_task('signin')")
            assert cur.fetchone() == (True,)
            cur.execute(
                "SELECT api.pkce_put_federated(%s, %s, 'android', %s, 'spoolwarden://cb', 'oidc', ARRAY['fed'], '', "
                "now(), '', '', '', 60)",
                (h_fed, uid_fed, challenge),
            )

    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT token_hash FROM auth.session WHERE user_id = %s", (uid,))
            s_ses = bytes(cur.fetchone()[0])
            cur.execute("SELECT token_hash FROM identity.service_account WHERE id = %s", (sa.id,))
            s_sa = bytes(cur.fetchone()[0])
            cur.execute("SELECT ref_hash FROM auth.code_grant")
            s_grant = bytes(cur.fetchone()[0])
            cur.execute("SELECT code_hash FROM auth.pkce_code WHERE user_id = %s", (uid,))
            s_pkce = bytes(cur.fetchone()[0])
            cur.execute("SELECT code_hash FROM auth.pkce_code WHERE user_id = %s", (uid_fed,))
            s_fed = bytes(cur.fetchone()[0])
    for presented, stored in ((h_ses, s_ses), (h_sa, s_sa), (h_grant, s_grant), (h_pkce, s_pkce), (h_fed, s_fed)):
        assert stored == _sha256(presented)

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (s_ses,))
            assert cur.fetchone() is None
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (h_ses,))
            assert cur.fetchone() == (uid,)
            cur.execute("SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)", (s_sa,))
            assert cur.fetchone() is None
            cur.execute("SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)", (h_sa,))
            assert cur.fetchone() == (sa.id,)
            cur.execute("SELECT ctx.begin_setup_code(%s, '127.0.0.1')", (s_grant,))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT ctx.begin_setup_code(%s, '127.0.0.1')", (h_grant,))
            assert cur.fetchone() == (True,)

    with helper.transaction():
        with helper.cursor() as cur:
            tx = SimpleNamespace(cur=cur)
            assert repos.sessions.code_grant_admin_level(tx, s_grant) is False
            assert repos.sessions.code_grant_admin_level(tx, h_grant) is True
            stored_scim = repos.federation.scim_token_get_hash(tx)
            assert stored_scim == _sha256(h_scim)
            assert repos.federation.scim_token_matches(tx, stored_scim) is False
            assert repos.federation.scim_token_matches(tx, h_scim) is True
            bad = repos.sessions.pkce_exchange_local(
                tx, code_hash=s_pkce, verifier_s256=challenge, redirect_uri="spoolwarden://cb",
                token_hash=secrets.token_bytes(32), client_ip=None, user_agent="",
            )
            assert bad.status == "invalid"
            good = repos.sessions.pkce_exchange_local(
                tx, code_hash=h_pkce, verifier_s256=challenge, redirect_uri="spoolwarden://cb",
                token_hash=secrets.token_bytes(32), client_ip=None, user_agent="",
            )
            assert good.status == "ok"

    with svc_w.transaction():
        with svc_w.cursor() as cur:
            cur.execute("SELECT ctx.begin_task('signin')")
            exch = "SELECT status FROM api.pkce_exchange(%s, %s, 'spoolwarden://cb', %s, NULL, '')"
            cur.execute(exch, (s_fed, challenge, secrets.token_bytes(32)))
            assert cur.fetchone() == ("invalid",)
            cur.execute(exch, (h_fed, challenge, secrets.token_bytes(32)))
            assert cur.fetchone() == ("ok",)


# ---------------------------------------------------------------- the auditor floor on the kit side


def test_auditor_min_aal_round_trips_and_asks_step_up_on_audit_routes():
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.auth import signin
    from spoolwarden.enterprise.auth.types import Assurance, Principal

    assert policy.DEFAULTS["sessions"]["auditor_min_aal"] == 1
    pol = policy._normalize_policy({"sessions": {"auditor_min_aal": 2}})
    assert pol["sessions"]["auditor_min_aal"] == 2
    again = policy._normalize_policy(policy._parse_xml(policy._render_xml(pol)))
    assert again["sessions"]["auditor_min_aal"] == 2
    assert policy._extract_pg_rows(again)[0]["auditor_min_aal"] == 2
    assert policy._normalize_policy({"sessions": {"auditor_min_aal": 9}})["sessions"]["auditor_min_aal"] <= 3

    def principal(aal: int) -> Principal:
        return Principal(
            type="user", id="usr_a1", username="a1", role_id="aud", admin_class=False,
            assurance=Assurance(amr=("pwd",), aal=aal, phishing_resistant=False, auth_time=datetime.now(timezone.utc)),
            session_id="ses_a1", source="local",
        )

    req = signin.step_up_requirement("enterprise.audit", 1, principal(1), pol)
    assert req is not None and req["error"] == "step_up_required" and req["required_aal"] == 2
    assert signin.step_up_requirement("enterprise.audit", 1, principal(2), pol) is None
    assert signin.step_up_requirement("spools.inventory", 1, principal(1), pol) is None
    assert signin.step_up_requirement("enterprise.audit", 1, principal(1), policy._normalize_policy({})) is None
