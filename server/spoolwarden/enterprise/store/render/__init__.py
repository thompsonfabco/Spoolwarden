"""Manifest-driven PostgreSQL privilege, RLS, view, partition, and vacuum renderer.

All dynamic SQL is constructed exclusively with ``psycopg.sql`` (``SQL``,
``Identifier``, ``Literal``, ``Composed``). No formatted SQL strings are used.
Every ``GRANT``/``REVOKE`` on a definer-owned function or view runs under
``SET ROLE <owner>`` before ``RESET ROLE`` (``sw_owner`` has ``INHERIT FALSE``).
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .grants import (
    EVENT_NEWEST_VIEW,
    _render_autovacuum,
    _render_function_grants,
    _render_partitions,
    _render_schema_usage,
    _render_views,
    ensure_partitions,
)
from .manifests import (
    _DEFAULT_MIGRATIONS,
    MANIFEST_PATH,
    _discover_migrations,
    _load_manifest,
    _parse_migration_meta,
    _seed_default_process_roles,
    _seed_test_context_key,
    backup_spec,
)
from .rls_policies import TableRlsSpec, _render_table_grants_and_rls, check_rls_gate
from .privilege_matrix import privilege_mismatches
from .roles import (
    _PROCESS_KEYS,
    _existing_base_tables,
    _existing_pg_roles,
    _existing_schemas,
    _render_manager_scopes,
    _resolve_roles,
    _set_role_default_privs,
    _table_columns,
)


def apply_manifest(conn: Any, *, additive: bool = False) -> None:
    """Render schema USAGE, table grants, forced RLS, policies, views, functions, vacuum, and partitions.

    When ``additive=True`` (older release running over a newer schema, §9.2),
    never drops policies/views or revokes privileges; only applies missing
    grants, policies, views, and partitions for objects named in this manifest.
    """
    from psycopg import sql

    manifest = _load_manifest()
    with conn.cursor() as cur:
        roles = _resolve_roles(cur, manifest)
        existing_roles = _existing_pg_roles(cur)
        existing_schemas = _existing_schemas(cur)
        base_tables = _existing_base_tables(cur)
        table_cols: dict[tuple[str, str], list[str]] = {
            key: _table_columns(cur, key[0], key[1])
            for key in manifest.tables
            if key in base_tables
        }

        _set_role_default_privs(cur, roles, existing_roles, sql)

        schema_usage: dict[str, set[str]] = {}

        # Render tables, forced RLS, and policies
        for key, tbl in manifest.tables.items():
            if key not in base_tables:
                continue
            _render_table_grants_and_rls(
                cur, sql, manifest, tbl, table_cols[key], roles, schema_usage,
                additive=additive,
            )

        # Render function EXECUTE grants before views (views reference ctx.*)
        _render_function_grants(
            cur, sql, manifest, roles, existing_roles, schema_usage,
            additive=additive,
        )

        # Render security-barrier views under SET ROLE sw_views
        _render_views(
            cur, sql, manifest, base_tables, table_cols, roles,
            existing_schemas, schema_usage, additive=additive,
        )

        # Finalize schema USAGE grants and default backup privileges
        _render_schema_usage(
            cur, sql, manifest, roles, existing_schemas, existing_roles,
            schema_usage, additive=additive,
        )

        # Autovacuum tuning on churn tables
        _render_autovacuum(cur, sql, manifest, base_tables)

        # The declared manager scopes (ctx._at_least_p)
        _render_manager_scopes(cur, manifest, additive=additive)

    # Monthly partitions and strict partition ACLs
    ensure_partitions(conn)

    # The installer's first policy version, when the database has none yet
    ensure_installer_policy(conn)


def refresh_rows(conn: Any) -> None:
    """The rows a render writes (manager scopes, the first policy version), without its grants and policies."""
    manifest = _load_manifest()
    with conn.cursor() as cur:
        _render_manager_scopes(cur, manifest, additive=False)
    ensure_installer_policy(conn)


def ensure_installer_policy(conn: Any) -> int | None:
    """Write the first `policy.document` version (actor_type 'installer', today's defaults) when none exists.

    Runs as sw_owner at the end of every render, so a freshly provisioned cluster (migrate) and the test template
    (`build_template_db`) start from the same first policy. A database that already holds a version is left as is.
    Returns the new version, or None when nothing was written.
    """
    from ..repos import policy as policy_repo

    with conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('policy.document') IS NOT NULL AND to_regclass('policy.device_role') IS NOT NULL"
        )
        row = cur.fetchone()
        if not (row and row[0]):
            return None
        return policy_repo.ensure_installer_version(cur)


def build_template_db(
    conn: Any,
    *,
    migrations_dir: Path | None = None,
    up_to: int | None = None,
) -> None:
    """Build a test template database in one transaction with zero dependency on migrate.py.

    Executes sorted SQL migrations from ``migrations_dir``, seeds ``ops.process_role``
    and a random test HMAC key in ``ctx.key``, renders the manifest (which writes the installer's first policy
    version, as on a freshly provisioned cluster), and runs ``check_rls_gate``.
    """
    from psycopg import sql

    mig_dir = Path(migrations_dir) if migrations_dir is not None else _DEFAULT_MIGRATIONS
    migrations = _discover_migrations(mig_dir, up_to)

    with conn.transaction():
        max_ver = 0
        with conn.cursor() as cur:
            for ver, path in migrations:
                raw = path.read_bytes()
                digest = hashlib.sha256(raw).digest()
                text = raw.decode("utf-8")
                kind, release = _parse_migration_meta(text)
                cur.execute(sql.SQL(text))
                max_ver = max(max_ver, ver)
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'ops' AND c.relname = 'schema_migration' AND c.relkind = 'r'"
                )
                if cur.fetchone():
                    cur.execute(
                        "INSERT INTO ops.schema_migration (version, name, kind, sha256, release) "
                        "VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (version) DO NOTHING",
                        (ver, path.stem.split("_", 1)[1], kind, digest, release),   # named as migrate.py does
                    )

            if max_ver > 0:
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'ops' AND c.relname = 'schema_state' AND c.relkind = 'r'"
                )
                if cur.fetchone():
                    cur.execute(
                        "INSERT INTO ops.schema_state (singleton, version, compatible_from) "
                        "VALUES (true, %s, %s) "
                        "ON CONFLICT (singleton) DO UPDATE "
                        "SET version = EXCLUDED.version, "
                        "    compatible_from = EXCLUDED.compatible_from, "
                        "    updated_at = now()",
                        (max_ver, max_ver),
                    )

            _seed_default_process_roles(cur, _PROCESS_KEYS)
            _seed_test_context_key(cur)

            # Check whether ctx.is_admin exists (0002_ctx_rls.sql applied) before rendering policies/views
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'ctx' AND p.proname = 'is_admin'"
            )
            has_ctx = cur.fetchone() is not None

        if has_ctx:
            apply_manifest(conn)
            check_rls_gate(conn)


__all__ = [
    "EVENT_NEWEST_VIEW",
    "MANIFEST_PATH",
    "TableRlsSpec",
    "_render_partitions",
    "apply_manifest",
    "backup_spec",
    "build_template_db",
    "check_rls_gate",
    "ensure_installer_policy",
    "ensure_partitions",
    "privilege_mismatches",
]
