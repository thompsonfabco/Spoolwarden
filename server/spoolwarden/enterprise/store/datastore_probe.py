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

_declared: dict[tuple, tuple] = {}      # (schema version, owner) -> (declared rights, declared tables that are missing)


def driver_missing() -> bool:
    """Whether this Python has no PostgreSQL client, so that no database can be asked at all (D1106)."""
    try:
        import psycopg  # noqa: F401
    except ImportError:
        return True
    return False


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


def bound_reason(database_xml: Path, state: Any) -> str:
    """For `datastore verify`, as root's read role and without writing: "" when the database that answers is the one
    the record is bound to, else why not (identity_mismatch, stale_dataset, cutover_unreadable, login_refused, database_unreachable)."""
    from ... import datastore_mode as dm
    from . import conninfo, datastore_identity

    try:
        import psycopg

        params = conninfo.build_conninfo_params(conninfo.load_config(database_xml), "helper_r")
        args = {**params, **PROBE_KEEPALIVES, "connect_timeout": str(DB_PROBE_TIMEOUT_S), "options": PROBE_OPTIONS}
        if args.get("target_session_attrs") == "read-write":     # as in probe_cutover
            args["target_session_attrs"] = "primary"
        with contextlib.closing(psycopg.connect(**args, autocommit=False)) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                datastore_identity._bound_target(cur, state)
    except dm.DatastoreRefused as exc:
        return exc.reason
    except Exception as exc:  # noqa: BLE001 - whatever else stops it is no answer; details may name the connection
        from ... import database_ask
        return "login_refused" if database_ask.server_refused(exc) else "database_unreachable"
    return ""


def count_sealed(database_xml: Path) -> int:
    """How many values sealed with a master key a database holds that the Hub does not use yet (the owner's own
    server, before Enterprise is on): read as helper_r, outside the mode guard. Raises when it does not answer."""
    import psycopg

    from . import conninfo, server_ca

    cfg = conninfo.load_config(database_xml)
    # the apply that makes the copy of a remote server's CA comes after this question: the named file until then
    named = cfg.sslrootcert if cfg.mode == "remote" and server_ca.problem() == "missing" else ""
    params = conninfo.build_conninfo_params(cfg, "helper_r", ca_file=named)
    args = {**params, **PROBE_KEEPALIVES, "connect_timeout": str(DB_PROBE_TIMEOUT_S), "options": PROBE_OPTIONS}
    if args.get("target_session_attrs") == "read-write":     # as in probe_cutover
        args["target_session_attrs"] = "primary"
    total = 0       # sealed values in the tables that are there
    with contextlib.closing(psycopg.connect(**args, autocommit=False)) as conn:
        with conn.cursor() as cur:
            for schema, table, query in (
                    ("policy", "config_secret", "SELECT count(*) FROM policy.config_secret"),
                    ("ops", "acme_account", "SELECT count(*) FROM ops.acme_account"),
                    ("ops", "sealed_secret", "SELECT count(*) FROM ops.sealed_secret")):
                # the catalogue, which every role sees: a database never migrated holds nothing
                cur.execute("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                            "ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s)", (schema, table))
                if cur.fetchone()[0]:
                    cur.execute(query)
                    total += cur.fetchone()[0]
        conn.rollback()
    return total


def check_service_binding() -> str:
    """Check the Hub's configured read role against the binding without opening a guarded pool. Then, without
    writing, the first of: "restore_pending" (an unfinished restore: the Hub's pool refuses every connection),
    "schema_mismatch" (a schema this release cannot use), "write_unavailable" (the write login reaches a database
    that takes no writes), "privilege_missing", or "". A write login that fails raises, as any connection does."""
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
            problem = _restore_problem(cursor) or _schema_problem(cursor)
            problem = problem or _write_login_problem(conninfo, cfg) or _rights_problem(cursor, cfg.roles["service_w"])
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


def _restore_problem(cursor: Any) -> str:
    from . import conninfo

    if conninfo.read_restore_pending_file() is not None:
        return "restore_pending"
    cursor.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
    return "restore_pending" if cursor.fetchone()[0] else ""


def _write_login_problem(conninfo: Any, cfg: Any) -> str:
    """Log in as the Hub's write role. The session is left able to write (libpq's "read-write" refuses a read-only one),
    and its one transaction is read-only."""
    import psycopg

    params = conninfo.build_conninfo_params(cfg, "service_w")
    params.update(PROBE_KEEPALIVES, connect_timeout="2",
                  options="-c statement_timeout=1000 -c lock_timeout=500 -c idle_in_transaction_session_timeout=2000")
    with psycopg.connect(**params, autocommit=False) as conn:
        conn.read_only = True
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_is_in_recovery() OR current_setting('default_transaction_read_only')::boolean")
            return "write_unavailable" if cursor.fetchone()[0] else ""


def _rights_problem(cursor: Any, writer: str) -> str:
    """Ask the catalog whether `writer` holds what the release declares for the Hub's write role: the rights on every
    table it writes (the table being there, and its schema's USAGE, included) and the call that opens a task."""
    cursor.execute("SELECT s.version, pg_catalog.pg_get_userbyid(d.datdba) FROM ops.schema_state s,"
                   " pg_catalog.pg_database d WHERE s.singleton AND d.datname = current_database()")
    version, owner = cursor.fetchone()
    if (version, owner) not in _declared:
        _declared[version, owner] = _write_rights(cursor, owner)
    rights, missing = _declared[version, owner]
    if missing or not rights:
        return "privilege_missing"
    schemas, tables, columns, privileges = (list(x) for x in zip(*rights))
    cursor.execute(
        "SELECT count(*) FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) AS w(s, t, col, priv)"
        "  LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = w.s"
        "  LEFT JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid AND c.relname = w.t"
        " WHERE c.oid IS NULL OR NOT pg_catalog.has_schema_privilege(%s, n.oid, 'USAGE')"
        "    OR NOT CASE WHEN w.col = '' THEN pg_catalog.has_table_privilege(%s, c.oid, w.priv)"
        "                ELSE pg_catalog.has_column_privilege(%s, c.oid, w.col, w.priv) END",
        (schemas, tables, columns, privileges, writer, writer, writer))
    lacking = cursor.fetchone()[0]
    cursor.execute("SELECT pg_catalog.has_function_privilege(%s, 'ctx.begin_task(text)', 'EXECUTE')", (writer,))
    return "privilege_missing" if lacking or not cursor.fetchone()[0] else ""


def _write_rights(cursor: Any, owner: str) -> tuple[list[tuple[str, str, str, str]], bool]:
    """((schema, table, column or "", privilege) on each table the manifest has the Hub write, whether one is missing)."""
    from psycopg import sql

    from .render import privilege_matrix as matrix
    from .render.manifests import _normalize_role_key

    manifest = matrix._load_manifest()
    roles = matrix._resolve_roles(cursor, manifest)
    roles["owner"] = owner          # the probe is not the owner
    written = {key for key, table in manifest.tables.items()
               if any(w.access == "direct" and _normalize_role_key(w.role) == "service_w" for w in table.writes)}
    there = written & matrix._existing_base_tables(cursor).keys()
    declared = matrix._expected_rights(cursor, sql, manifest, there, roles)
    rights = sorted((s, t, c, p) for s, t, c, role, p in declared if role == roles["service_w"])
    return rights, there != written
