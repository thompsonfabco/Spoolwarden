"""Proving tests for PostgreSQL grants, ownership, partition ACLs, views, and static SQL lint."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest


_LOGIN_ROLES = (
    "sw_owner",
    "sw_service_r",
    "sw_service_w",
    "sw_web_r",
    "sw_helper_r",
    "sw_helper_w",
    "sw_backup",
)
_RUNTIME_ROLES = (
    "sw_service_r",
    "sw_service_w",
    "sw_web_r",
    "sw_helper_r",
    "sw_helper_w",
    "sw_backup",
)
_READ_ROLES = ("sw_service_r", "sw_web_r", "sw_helper_r", "sw_backup")
_DEFINER_ROLES = ("sw_owner", "sw_views", "sw_ctx", "sw_mint", "sw_api")
_ALL_11_ROLES = (*_DEFINER_ROLES, *_RUNTIME_ROLES)


# ---------------------------------------------------------------- function & definer invariants


def test_internal_ctx_functions_never_granted_and_no_public_execute(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        # 1. ctx._mac, ctx._set, ctx._get have ZERO external EXECUTE grants
        cur.execute(
            "SELECT p.oid, n.nspname::text, p.proname::text, "
            "       COALESCE( "
            "         (SELECT array_agg(DISTINCT COALESCE(gr.rolname::text, 'PUBLIC')) "
            "            FROM pg_catalog.aclexplode(p.proacl) ax "
            "            LEFT JOIN pg_catalog.pg_roles gr ON gr.oid = ax.grantee), "
            "         ARRAY[]::text[] "
            "       ) AS grantees "
            "  FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            " WHERE n.nspname = 'ctx' AND p.proname IN ('_mac', '_set', '_get')"
        )
        rows = cur.fetchall()
        assert {r[2] for r in rows} == {"_mac", "_set", "_get"}
        for oid, _nsp, fname, grantees in rows:
            assert [g for g in grantees if g != "sw_ctx"] == [], (
                f"ctx.{fname} unexpectedly granted to {grantees}"
            )
            for role in _ALL_11_ROLES:
                if role == "sw_ctx":
                    continue
                cur.execute("SELECT has_function_privilege(%s, %s::oid, 'EXECUTE')", (role, oid))
                assert cur.fetchone()[0] is False, f"{role} has EXECUTE on ctx.{fname}"

        # 2. ZERO PUBLIC EXECUTE on any non-system function
        cur.execute(
            "SELECT n.nspname::text, p.proname::text "
            "  FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            " WHERE n.nspname NOT LIKE 'pg_%%' "
            "   AND n.nspname <> 'information_schema' "
            "   AND EXISTS ( "
            "     SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) ax "
            "      WHERE ax.grantee = 0 AND ax.privilege_type = 'EXECUTE' "
            "   )"
        )
        assert cur.fetchall() == []

        # 3. Read roles have ZERO EXECUTE on api.* and ZERO USAGE on schema api
        for r in _READ_ROLES:
            cur.execute("SELECT has_schema_privilege(%s, 'api', 'USAGE')", (r,))
            assert cur.fetchone()[0] is False, f"{r} must not have USAGE on schema api"
            cur.execute(
                "SELECT p.proname::text "
                "  FROM pg_catalog.pg_proc p "
                "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                " WHERE n.nspname = 'api' "
                "   AND has_function_privilege(%s, p.oid, 'EXECUTE')",
                (r,),
            )
            assert cur.fetchall() == [], f"{r} must not have EXECUTE on any api.* function"

        # 4. Every SECURITY DEFINER function pins search_path and is owned by a definer role
        cur.execute(
            "SELECT n.nspname::text, p.proname::text, r.rolname::text, p.proconfig "
            "  FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "  JOIN pg_catalog.pg_roles r ON r.oid = p.proowner "
            " WHERE p.prosecdef "
            "   AND n.nspname NOT LIKE 'pg_%%' "
            "   AND n.nspname <> 'information_schema'"
        )
        secdef_rows = cur.fetchall()
        assert secdef_rows
        for nsp, fname, fn_owner, proconfig in secdef_rows:
            assert fn_owner in _DEFINER_ROLES, f"{nsp}.{fname} owned by {fn_owner}"
            cfg = set(proconfig or ())
            assert "search_path=pg_catalog, pg_temp" in cfg, f"{nsp}.{fname} bad search_path: {cfg}"


# ---------------------------------------------------------------- restore_state.restore_pending & self-check


def test_all_seven_login_roles_can_select_restore_pending_and_self_check_tables(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO restore_state.restore_pending (singleton, restore_id, step, dump_sha256) "
                "VALUES (true, 'rst_test01', 'started', %s)",
                (b"\xab" * 32,),
            )

    for role in _LOGIN_ROLES:
        conn = pg_role_conn(role)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT restore_id, step FROM restore_state.restore_pending")
                assert cur.fetchone() == ("rst_test01", "started"), f"{role} could not see restore_pending"
                cur.execute("SELECT version, compatible_from FROM ops.schema_state")
                assert cur.fetchone() is not None, f"{role} could not read ops.schema_state"
                cur.execute("SELECT count(*) FROM ops.process_role")
                assert cur.fetchone()[0] >= 6, f"{role} could not read ops.process_role"

        if role != "sw_owner":
            with conn.transaction():
                with conn.cursor() as cur:
                    # read-write first: the grants are the barrier, not a read role's read-only default (25006)
                    cur.execute("SET TRANSACTION READ WRITE")
                    with pytest.raises(Exception) as exc_info:
                        cur.execute("DELETE FROM restore_state.restore_pending")
                    assert getattr(exc_info.value, "sqlstate", "") == "42501"


# ---------------------------------------------------------------- owns-nothing & role attributes


def test_runtime_roles_own_nothing_and_role_attributes_locked(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        # public schema dropped
        cur.execute("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'public'")
        assert cur.fetchone() is None

        # All 11 roles exist with strict attributes
        cur.execute(
            "SELECT rolname::text, rolsuper, rolcreaterole, rolcreatedb, "
            "       rolreplication, rolbypassrls, rolinherit "
            "  FROM pg_catalog.pg_roles "
            " WHERE rolname = ANY(%s)",
            (list(_ALL_11_ROLES),),
        )
        role_rows = cur.fetchall()
        assert {r[0] for r in role_rows} == set(_ALL_11_ROLES)
        for rname, r_sup, r_cr, r_cdb, r_rep, r_byp, r_inh in role_rows:
            assert (r_sup, r_cr, r_cdb, r_rep, r_byp, r_inh) == (
                False, False, False, False, False, False
            ), f"role {rname} has unexpected privilege flags"

        # Runtime roles own ZERO relations, functions, or schemas
        cur.execute(
            "SELECT r.rolname::text, c.relname::text "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            " WHERE r.rolname = ANY(%s)",
            (list(_RUNTIME_ROLES),),
        )
        assert cur.fetchall() == []

        cur.execute(
            "SELECT r.rolname::text, p.proname::text "
            "  FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_roles r ON r.oid = p.proowner "
            " WHERE r.rolname = ANY(%s)",
            (list(_RUNTIME_ROLES),),
        )
        assert cur.fetchall() == []

        cur.execute(
            "SELECT r.rolname::text, n.nspname::text "
            "  FROM pg_catalog.pg_namespace n "
            "  JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
            " WHERE r.rolname = ANY(%s)",
            (list(_RUNTIME_ROLES),),
        )
        assert cur.fetchall() == []


# ---------------------------------------------------------------- forbidden matrix & hardening


def test_independent_forbidden_matrix_and_ddl_refusals(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        # ctx.key readable ONLY by sw_owner and sw_ctx
        for role in _RUNTIME_ROLES:
            cur.execute("SELECT has_table_privilege(%s, 'ctx.key', 'SELECT')", (role,))
            assert cur.fetchone()[0] is False, f"{role} must not read ctx.key"

        # sw_service_r: no base table SELECT on domain tables, no INSERT/UPDATE/DELETE anywhere
        for tbl in (
            "identity.app_user",
            "identity.credential_password",
            "identity.credential_webauthn",
            "auth.challenge",
            "auth.session",
            "auth.session_seal",
            "policy.config_secret",
            "audit.event",
        ):
            cur.execute("SELECT has_table_privilege('sw_service_r', %s, 'SELECT')", (tbl,))
            assert cur.fetchone()[0] is False, f"sw_service_r must not SELECT {tbl}"
            for priv in ("INSERT", "UPDATE", "DELETE"):
                cur.execute("SELECT has_table_privilege('sw_service_r', %s, %s)", (tbl, priv))
                assert cur.fetchone()[0] is False

        # sw_service_w: no SELECT on v_* views, no secret tables
        cur.execute(
            "SELECT n.nspname::text, c.relname::text "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            " WHERE c.relkind = 'v' AND n.nspname IN ('v_self','v_manager','v_auditor','v_admin')"
        )
        for nsp, vname in cur.fetchall():
            cur.execute("SELECT has_table_privilege('sw_service_w', %s, 'SELECT')", (f"{nsp}.{vname}",))
            assert cur.fetchone()[0] is False, f"sw_service_w must not SELECT {nsp}.{vname}"

        for tbl in (
            "identity.credential_password",
            "identity.credential_totp",
            "identity.credential_webauthn",
            "auth.challenge",
            "auth.session_seal",
            "policy.config_secret",
        ):
            cur.execute("SELECT has_table_privilege('sw_service_w', %s, 'SELECT')", (tbl,))
            assert cur.fetchone()[0] is False

        # sw_web_r: cannot call task/service_account/setup_code/device openers
        for fname in ("begin_task", "begin_service_account", "begin_setup_code", "begin_device"):
            cur.execute(
                "SELECT has_function_privilege('sw_web_r', p.oid, 'EXECUTE') "
                "  FROM pg_catalog.pg_proc p "
                "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                " WHERE n.nspname = 'ctx' AND p.proname = %s",
                (fname,),
            )
            assert cur.fetchone()[0] is False, f"sw_web_r must not execute ctx.{fname}"

        # sw_web_r has no USAGE on v_manager, v_auditor, v_admin
        for vschema in ("v_manager", "v_auditor", "v_admin"):
            cur.execute("SELECT has_schema_privilege('sw_web_r', %s, 'USAGE')", (vschema,))
            assert cur.fetchone()[0] is False

    # Every runtime role refused DDL, TEMP tables, SET ROLE, COPY PROGRAM, CREATE EXTENSION, LOAD
    forbidden_stmts = (
        "CREATE TEMP TABLE _evil_tmp (x int)",
        "SET ROLE sw_owner",
        "COPY (SELECT 1) TO PROGRAM 'true'",
        "CREATE EXTENSION pgcrypto",
        "LOAD 'auto_explain'",
    )
    for role in _RUNTIME_ROLES:
        conn = pg_role_conn(role)
        for stmt in forbidden_stmts:
            with conn.transaction():
                with conn.cursor() as cur:
                    # read-write first, so a read role's read-only default (25006) never stands in for a missing
                    # grant: only a privilege refusal counts
                    cur.execute("SET TRANSACTION READ WRITE")
                    with pytest.raises(Exception) as exc_info:
                        cur.execute(stmt)
                    sqlstate = getattr(exc_info.value, "sqlstate", "")
                    assert sqlstate == "42501", (
                        f"{role} executing {stmt!r} gave unexpected sqlstate={sqlstate!r}"
                    )


# ---------------------------------------------------------------- views, barriers, partitions, sw_mint & sw_api


def test_views_are_usable_owned_by_sw_views_with_security_barrier(pg_role_conn):
    from psycopg import sql

    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute(
            "SELECT n.nspname::text, c.relname::text, r.rolname::text, c.reloptions "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "  JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            " WHERE c.relkind = 'v' "
            "   AND n.nspname IN ('v_self', 'v_manager', 'v_auditor', 'v_admin') "
            " ORDER BY n.nspname, c.relname"
        )
        views = cur.fetchall()
        assert views, "Expected generated security-barrier views"
        for nsp, vname, vowner, relopts in views:
            assert vowner == "sw_views", f"{nsp}.{vname} owned by {vowner}"
            assert "security_barrier=true" in set(relopts or ()), f"{nsp}.{vname} lacks security_barrier"
            # Verify no secret_hash / secret column leaked into any view
            cur.execute(
                "SELECT a.attname::text "
                "  FROM pg_catalog.pg_attribute a "
                "  JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                " WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped",
                (nsp, vname),
            )
            cols = {r[0] for r in cur.fetchall()}
            assert not (cols & {"token_hash", "key_enc", "phc", "seed_enc", "code_hash"}), (
                f"Sensitive column leaked in {nsp}.{vname}: {cols}"
            )

    # Execute every view granted to sw_service_r and sw_web_r (proves ctx.* EXECUTE + sw_views RLS)
    for role in ("sw_service_r", "sw_web_r"):
        with owner.cursor() as cur:
            cur.execute(
                "SELECT n.nspname::text, c.relname::text "
                "  FROM pg_catalog.pg_class c "
                "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                " WHERE c.relkind = 'v' "
                "   AND n.nspname IN ('v_self', 'v_manager', 'v_auditor', 'v_admin') "
                "   AND has_table_privilege(%s, c.oid, 'SELECT') "
                " ORDER BY n.nspname, c.relname",
                (role,),
            )
            granted_views = cur.fetchall()
        assert granted_views, f"Expected at least one granted view for {role}"
        conn = pg_role_conn(role)
        with conn.transaction():
            with conn.cursor() as cur:
                for nsp, vname in granted_views:
                    cur.execute(
                        sql.SQL("SELECT * FROM {}.{} LIMIT 0").format(
                            sql.Identifier(nsp), sql.Identifier(vname)
                        )
                    )


def test_partition_acls_owner_and_backup_only(pg_role_conn):
    from psycopg import sql

    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        for parent_schema, parent_name in (("audit", "event"), ("identity", "service_account_use")):
            cur.execute(
                "SELECT cn.nspname::text, ch.relname::text, "
                "       COALESCE( "
                "         (SELECT array_agg(DISTINCT COALESCE(gr.rolname::text, 'PUBLIC')) "
                "            FROM pg_catalog.aclexplode(ch.relacl) ax "
                "            LEFT JOIN pg_catalog.pg_roles gr ON gr.oid = ax.grantee), "
                "         ARRAY[]::text[] "
                "       ) AS grantees "
                "  FROM pg_catalog.pg_inherits i "
                "  JOIN pg_catalog.pg_class p ON p.oid = i.inhparent "
                "  JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace "
                "  JOIN pg_catalog.pg_class ch ON ch.oid = i.inhrelid "
                "  JOIN pg_catalog.pg_namespace cn ON cn.oid = ch.relnamespace "
                " WHERE pn.nspname = %s AND p.relname = %s "
                " ORDER BY ch.relname",
                (parent_schema, parent_name),
            )
            parts = cur.fetchall()
            assert len(parts) >= 4, f"Expected >= 4 monthly partitions for {parent_schema}.{parent_name}"
            for p_nsp, p_name, grantees in parts:
                assert set(grantees) <= {"sw_owner", "sw_backup"}, (
                    f"Partition {p_nsp}.{p_name} has disallowed grantees: {grantees}"
                )

        # Direct partition SELECT refused for sw_service_r
        sample_nsp, sample_part = parts[0][0], parts[0][1]

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            with pytest.raises(Exception) as exc_info:
                cur.execute(
                    sql.SQL("SELECT * FROM {}.{} LIMIT 1").format(
                        sql.Identifier(sample_nsp), sql.Identifier(sample_part)
                    )
                )
            assert getattr(exc_info.value, "sqlstate", "") == "42501"


def test_sw_mint_and_sw_api_grants_and_single_command_policies(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        # Only sw_mint (and sw_owner) has INSERT on auth.session
        for role in (*_RUNTIME_ROLES, "sw_views", "sw_ctx", "sw_api"):
            cur.execute("SELECT has_table_privilege(%s, 'auth.session', 'INSERT')", (role,))
            assert cur.fetchone()[0] is False, f"{role} must not have INSERT on auth.session"
        cur.execute("SELECT has_table_privilege('sw_mint', 'auth.session', 'INSERT')")
        assert cur.fetchone()[0] is True

        # sw_mint SELECT + policy on policy.document, policy.role, identity.app_user, ops.process_role
        for tbl_schema, tbl_name in (
            ("policy", "document"),
            ("policy", "role"),
            ("identity", "app_user"),
            ("ops", "process_role"),
        ):
            cur.execute(
                "SELECT has_table_privilege('sw_mint', %s, 'SELECT')",
                (f"{tbl_schema}.{tbl_name}",),
            )
            assert cur.fetchone()[0] is True
            cur.execute(
                "SELECT cmd::text FROM pg_catalog.pg_policies "
                "WHERE schemaname = %s AND tablename = %s AND 'sw_mint' = ANY(roles)",
                (tbl_schema, tbl_name),
            )
            assert "SELECT" in {r[0] for r in cur.fetchall()}

        # sw_mint has 3 separate single-command policies on auth.session
        cur.execute(
            "SELECT cmd::text FROM pg_catalog.pg_policies "
            "WHERE schemaname = 'auth' AND tablename = 'session' AND 'sw_mint' = ANY(roles)"
        )
        assert {r[0] for r in cur.fetchall()} == {"SELECT", "INSERT", "DELETE"}

        # R5-03: sw_api has INSERT/UPDATE/DELETE on audit.condition and ZERO SELECT on audit.event
        for priv in ("INSERT", "UPDATE", "DELETE"):
            cur.execute("SELECT has_table_privilege('sw_api', 'audit.condition', %s)", (priv,))
            assert cur.fetchone()[0] is True
        cur.execute(
            "SELECT cmd::text FROM pg_catalog.pg_policies "
            "WHERE schemaname = 'audit' AND tablename = 'condition' AND 'sw_api' = ANY(roles)"
        )
        assert {"INSERT", "UPDATE", "DELETE"} <= {r[0] for r in cur.fetchall()}

        cur.execute("SELECT has_table_privilege('sw_api', 'audit.event', 'SELECT')")
        assert cur.fetchone()[0] is False
        cur.execute("SELECT has_table_privilege('sw_api', 'audit.event', 'INSERT')")
        assert cur.fetchone()[0] is True


# ---------------------------------------------------------------- static AST & migration lint (runs everywhere)


def test_render_py_has_zero_formatted_sql():
    render_dir = (
        Path(__file__).resolve().parents[1]
        / "spoolwarden"
        / "enterprise"
        / "store"
        / "render"
    )
    for render_path in sorted(render_dir.rglob("*.py")):
        tree = ast.parse(render_path.read_text(encoding="utf-8"), filename=str(render_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
                assert node.args, f"{render_path.name}: execute() called with no SQL argument"
                arg0 = node.args[0]
                assert not isinstance(arg0, ast.JoinedStr), f"{render_path.name}: f-string SQL passed to execute()"
                if isinstance(arg0, ast.BinOp) and isinstance(arg0.op, (ast.Mod, ast.Add)):
                    pytest.fail(f"{render_path.name}: string formatting/concatenation passed directly to execute()")
                if (
                    isinstance(arg0, ast.Call)
                    and isinstance(arg0.func, ast.Attribute)
                    and arg0.func.attr == "format"
                    and isinstance(arg0.func.value, ast.Constant)
                    and isinstance(arg0.func.value.value, str)
                ):
                    pytest.fail(f"{render_path.name}: str.format() SQL passed directly to execute()")


def test_0002_ctx_rls_sql_lint_and_grant_before_reset_role():
    mig_path = (
        Path(__file__).resolve().parents[1]
        / "spoolwarden"
        / "enterprise"
        / "store"
        / "migrations"
        / "0002_ctx_rls.sql"
    )
    text = mig_path.read_text(encoding="utf-8")
    assert "-- kind: expand" in text
    assert "CONCURRENTLY" not in text.upper()
    assert not re.search(r"\bDROP\s+(TABLE|SCHEMA|FUNCTION|COLUMN)\b", text, re.IGNORECASE)
    assert not re.search(r"\bRENAME\s+(TO|COLUMN)\b", text, re.IGNORECASE)

    # Every GRANT EXECUTE on sw_ctx-owned functions must appear BEFORE RESET ROLE
    set_idx = text.index("SET ROLE sw_ctx;")
    reset_idx = text.index("RESET ROLE;")
    assert set_idx < reset_idx
    for m in re.finditer(r"GRANT\s+EXECUTE\s+ON\s+FUNCTION", text, re.IGNORECASE):
        assert set_idx < m.start() < reset_idx, "GRANT EXECUTE must run under SET ROLE sw_ctx before RESET ROLE"

    # Zero dynamic SQL (EXECUTE / format() inside $$ function bodies)
    for body_match in re.finditer(r"\$\$(.*?)\$\$", text, re.DOTALL):
        body = body_match.group(1)
        assert not re.search(r"\bEXECUTE\b", body, re.IGNORECASE), "Dynamic EXECUTE in 0002 function body"
        assert not re.search(r"\bformat\s*\(", body, re.IGNORECASE), "format() in 0002 function body"
