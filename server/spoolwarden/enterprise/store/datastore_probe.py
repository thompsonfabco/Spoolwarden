"""Root's read-only check of the PostgreSQL cutover row for the database mode record (DB-01-T02 plan 4.2).

Lives under enterprise/store/ because only the store modules import psycopg (invariant 13, ruling D85);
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
    except Exception as e:  # noqa: BLE001 - no settings to connect with is "does not answer" (T02-D6 row)
        return DB_NO_ANSWER, f"no connection settings ({type(e).__name__})"
    try:
        import psycopg
        from psycopg import sql
    except ImportError as e:
        return DB_NO_ANSWER, f"no PostgreSQL client ({type(e).__name__})"
    args = {**params, **PROBE_KEEPALIVES, "connect_timeout": str(DB_PROBE_TIMEOUT_S), "options": PROBE_OPTIONS}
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
