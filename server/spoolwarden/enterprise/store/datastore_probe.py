"""Read-only PostgreSQL checks for root's mode record and Hub readiness.

Lives under enterprise/store/ because only the store modules import psycopg;
datastore_mode.probe_database calls it. The answers, timeouts and error mapping are datastore_mode's."""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from ...datastore_mode import (
    DB_NO_ANSWER,
    DB_NO_ROW,
    DB_PROBE_TIMEOUT_S,
    DB_ROW,
    DB_UNREADABLE,
    PROBE_KEEPALIVES,
    PROBE_OPTIONS,
    SINGLETON_NAME,
    SINGLETON_SCHEMA,
    SINGLETON_TABLE,
)

_declared: dict[tuple, list] = {}       # (schema version, roles) -> the write rights declared for the Hub's write role


def probe_cutover(database_xml: Path) -> tuple[str, str]:
    """datastore_mode.probe_database's work: (DB_ROW | DB_NO_ROW | DB_NO_ANSWER | DB_UNREADABLE, note); see there."""
    try:
        from . import conninfo
        cfg = conninfo.load_config(database_xml)
        params = conninfo.build_conninfo_params(cfg, "helper_r")
    except Exception as e:  # noqa: BLE001 - no settings to connect with is "does not answer"
        return DB_NO_ANSWER, f"no connection settings ({type(e).__name__})"
    try:
        import psycopg
        from psycopg import sql
    except ImportError as e:
        return DB_NO_ANSWER, f"no PostgreSQL client ({type(e).__name__})"
    args = {**params, **PROBE_KEEPALIVES, "connect_timeout": str(DB_PROBE_TIMEOUT_S), "options": PROBE_OPTIONS}
    if args.get("target_session_attrs") == "read-write":
        # libpq's "read-write" refuses a session whose default_transaction_read_only is on, which is what this
        # probe asks for (PROBE_OPTIONS) and what sw_helper_r's role default sets: a remote database would always
        # read as "does not answer". "primary" keeps the intent (never a hot standby) without that check.
        args["target_session_attrs"] = "primary"
    try:
        conn = psycopg.connect(**args, autocommit=False)
    except (psycopg.OperationalError, OSError, TimeoutError) as e:
        return DB_NO_ANSWER, f"the database did not answer ({type(e).__name__})"
    try:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (SINGLETON_TABLE,))
            (exists,) = cur.fetchone()
            if not exists:
                return DB_NO_ROW, f"no cutover table ({SINGLETON_TABLE})"
            cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(
                sql.Identifier(SINGLETON_SCHEMA, SINGLETON_NAME)))
            (has_row,) = cur.fetchone()
    except (psycopg.OperationalError, TimeoutError) as e:
        return DB_NO_ANSWER, f"the database stopped answering ({type(e).__name__})"
    except psycopg.Error as e:
        return DB_UNREADABLE, f"{DB_UNREADABLE}: {SINGLETON_TABLE} could not be read ({type(e).__name__})"
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()
    return (DB_ROW, "cutover row found") if has_row else (DB_NO_ROW, "no cutover row")


def check_service_binding() -> str:
    """Check the Hub's configured read role against the binding without opening a guarded pool. Then, without
    writing: "schema_mismatch" for a schema this release cannot use, "privilege_missing" when the Hub's write role
    lacks a declared write right, "" when neither."""
    import psycopg

    from ... import datastore_mode as dm
    from . import conninfo, datastore_identity

    state = dm.read_mode()
    if state.mode != dm.ENTERPRISE_PG or state.record is None:
        raise dm.DatastoreRefused("identity_mismatch", mode=state.mode)
    cfg = conninfo.load_config()
    params = conninfo.build_conninfo_params(cfg, "service_r")
    params.update(PROBE_KEEPALIVES, connect_timeout="2",
                  options="-c default_transaction_read_only=on -c statement_timeout=1000 "
                          "-c lock_timeout=500 -c idle_in_transaction_session_timeout=2000")
    with psycopg.connect(**params, autocommit=False) as conn:
        conn.read_only = True
        with conn.cursor() as cursor:
            target = datastore_identity._bound_target(cursor, state)
            problem = _schema_problem(cursor) or _rights_problem(cursor, cfg.roles["service_w"])
    # Pool checks allow roles without cluster metadata access. Readiness must prove the entire binding.
    if target.system_identifier is None:
        raise dm.DatastoreRefused("identity_mismatch", mode=state.mode)
    target.require_current(dm.read_mode())
    return problem


def _schema_problem(cursor: Any) -> str:
    """The rule a start of the Hub applies: a newer schema that says it stays compatible is ready."""
    from . import migrate

    cursor.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
    row = cursor.fetchone()
    try:
        migrate.check_compatibility(*((int(row[0]), int(row[1])) if row else (0, 0)))
    except migrate.SchemaIncompatibleError:
        return "schema_mismatch"
    return ""


def _rights_problem(cursor: Any, writer: str) -> str:
    """Ask the catalog whether `writer` holds every write right the release declares for it."""
    cursor.execute("SELECT s.version, pg_catalog.pg_get_userbyid(d.datdba) FROM ops.schema_state s,"
                   " pg_catalog.pg_database d WHERE s.singleton AND d.datname = current_database()")
    version, owner = cursor.fetchone()
    key = (version, owner, writer)
    if key not in _declared:
        _declared[key] = _write_rights(cursor, owner, writer)
    schemas, tables, columns, privileges = (list(x) for x in zip(*_declared[key]))
    cursor.execute(
        "SELECT count(*) FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) AS w(s, t, col, priv)"
        "  JOIN pg_catalog.pg_namespace n ON n.nspname = w.s"
        "  JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid AND c.relname = w.t"
        " WHERE NOT CASE WHEN w.col = '' THEN pg_catalog.has_table_privilege(%s, c.oid, w.priv)"
        "                ELSE pg_catalog.has_column_privilege(%s, c.oid, w.col, w.priv) END",
        (schemas, tables, columns, privileges, writer, writer))
    return "privilege_missing" if cursor.fetchone()[0] else ""


def _write_rights(cursor: Any, owner: str, writer: str) -> list[tuple[str, str, str, str]]:
    """(schema, table, column or "", privilege) of every declared write right, read from the manifest."""
    from psycopg import sql

    from .render import privilege_matrix as matrix

    manifest = matrix._load_manifest()
    roles = matrix._resolve_roles(cursor, manifest)
    roles["owner"] = owner          # the probe is not the owner
    declared = matrix._expected_rights(cursor, sql, manifest, matrix._existing_base_tables(cursor), roles)
    return sorted((s, t, c, p) for s, t, c, role, p in declared if role == writer and p in ("INSERT", "UPDATE", "DELETE"))
