"""Read-only PostgreSQL checks for root's mode record and Hub readiness.

Lives under enterprise/store/ because only the store modules import psycopg;
datastore_mode.probe_database calls it. The answers, timeouts and error mapping are datastore_mode's."""
from __future__ import annotations

import contextlib
from pathlib import Path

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


def check_service_binding() -> None:
    """Check the Hub's configured read role against the binding without opening a guarded pool."""
    import psycopg

    from ... import datastore_mode as dm
    from . import conninfo, datastore_identity

    state = dm.read_mode()
    if state.mode != dm.ENTERPRISE_PG or state.record is None:
        raise dm.DatastoreRefused("identity_mismatch", mode=state.mode)
    params = conninfo.build_conninfo_params(conninfo.load_config(), "service_r")
    params.update(PROBE_KEEPALIVES, connect_timeout="2",
                  options="-c default_transaction_read_only=on -c statement_timeout=1000 "
                          "-c lock_timeout=500 -c idle_in_transaction_session_timeout=2000")
    with psycopg.connect(**params, autocommit=False) as conn:
        conn.read_only = True
        with conn.cursor() as cursor:
            target = datastore_identity._bound_target(cursor, state)
    # Pool checks allow roles without cluster metadata access. Readiness must prove the entire binding.
    if target.system_identifier is None:
        raise dm.DatastoreRefused("identity_mismatch", mode=state.mode)
    target.require_current(dm.read_mode())
