"""PostgreSQL repositories for Enterprise storage."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from ..errors import ConstraintViolation

if TYPE_CHECKING:
    from ..tx import Tx

_T = TypeVar("_T")


def _pg_sql() -> Any:
    """Lazily import psycopg.sql so importing repos never pulls psycopg when Enterprise is off."""
    from psycopg import sql
    return sql


def _pg_errors() -> Any:
    """Lazily import psycopg.errors."""
    from psycopg import errors
    return errors


def _require_utc(dt: datetime, name: str = "timestamp") -> datetime:
    if not isinstance(dt, datetime):
        raise ValueError(f"{name} must be a datetime")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware UTC")
    return dt.astimezone(timezone.utc)


def _opt_utc(dt: datetime | None, name: str = "timestamp") -> datetime | None:
    if dt is None:
        return None
    return _require_utc(dt, name)


def _require_hash32(val: bytes, name: str = "hash") -> bytes:
    if not isinstance(val, (bytes, bytearray, memoryview)):
        raise ValueError(f"{name} must be 32 raw bytes")
    raw = bytes(val)
    if len(raw) != 32:
        raise ValueError(f"{name} must be 32 bytes, got {len(raw)}")
    return raw


def _as_bytes(val: Any) -> bytes:
    if isinstance(val, bytes):
        return val
    return bytes(val)


def _as_ip_str(val: Any) -> str | None:
    if val is None:
        return None
    return str(val)


def _can_select(tx: Tx, qualified_name: str) -> bool:
    """Return True if the relation exists and current_user has schema USAGE and table SELECT."""
    if "." not in qualified_name:
        return False
    schema, table = qualified_name.split(".", 1)
    tx.cur.execute(
        "SELECT EXISTS ("
        "  SELECT 1"
        "    FROM pg_catalog.pg_class c"
        "    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
        "   WHERE n.nspname = %s"
        "     AND c.relname = %s"
        "     AND pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE')"
        "     AND pg_catalog.has_table_privilege(current_user, c.oid, 'SELECT')"
        ")",
        (schema, table),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def _is_helper_writer(tx: Tx) -> bool:
    """Return True when the transaction runs as helper_w (or owner) rather than service_w."""
    if getattr(tx, "_spool_source", None) == "root":
        return True
    from .. import migrate

    roles = migrate._configured_roles()    # the owner has no ops.process_role row
    tx.cur.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM ops.process_role pr "
        "   WHERE pr.process = 'helper_w' AND pr.role = current_user"
        ") OR current_user IN (%s, %s)",
        (roles["helper_w"], roles["owner"]),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def _rel_columns(tx: Tx, qualified_name: str) -> set[str]:
    """Return the set of active column names on an existing table or view."""
    tx.cur.execute(
        "SELECT a.attname "
        "FROM pg_catalog.pg_attribute a "
        "WHERE a.attrelid = pg_catalog.to_regclass(%s) "
        "AND a.attnum > 0 AND NOT a.attisdropped",
        (qualified_name,),
    )
    return {str(r[0]) for r in tx.cur.fetchall()}


def _resolve_read_rel(
    tx: Tx,
    base_schema: str,
    base_table: str,
    *,
    manager_scope: str | None = None,
    view_names: tuple[str, ...] | None = None,
    levels: tuple[str, ...] = ("admin", "manager", "self"),
) -> tuple[str, str, set[str]] | None:
    """Pick the direct base table (for helper_r/helper_w/owner) or the best readable v_* view."""
    base_qual = f"{base_schema}.{base_table}"
    if _can_select(tx, base_qual):
        return base_schema, base_table, _rel_columns(tx, base_qual)

    is_admin = False
    is_manager = False
    if "admin" in levels:
        tx.cur.execute("SELECT ctx.is_admin()")
        row = tx.cur.fetchone()
        is_admin = bool(row and row[0])
    if not is_admin and "manager" in levels and manager_scope is not None:
        tx.cur.execute("SELECT ctx.at_least('manager', %s)", (manager_scope,))
        row = tx.cur.fetchone()
        is_manager = bool(row and row[0])

    candidate_schemas: list[str] = []
    if is_admin and "admin" in levels:
        candidate_schemas.append("v_admin")
    if (is_admin or is_manager) and "manager" in levels:
        candidate_schemas.append("v_manager")
    if "self" in levels:
        candidate_schemas.append("v_self")

    names = view_names if view_names is not None else (base_table,)
    for v_schema in candidate_schemas:
        for v_name in names:
            qual = f"{v_schema}.{v_name}"
            if _can_select(tx, qual):
                return v_schema, v_name, _rel_columns(tx, qual)
    return None


def _with_id_retry(
    tx: Tx,
    fn: Callable[[], _T],
    *,
    pk_constraints: tuple[str, ...],
    max_attempts: int = 5,
) -> _T:
    """Execute an INSERT using ops.new_id() with SAVEPOINT retry on PK SQLSTATE 23505 collision."""
    pg_errors = _pg_errors()
    for attempt in range(max_attempts):
        tx.cur.execute("SAVEPOINT sw_id_retry")
        try:
            result = fn()
        except (pg_errors.UniqueViolation, ConstraintViolation) as exc:
            # tx.cur raises store errors at execute; a raw driver cursor still raises UniqueViolation.
            if isinstance(exc, ConstraintViolation) and exc.sqlstate != "23505":
                tx.cur.execute("ROLLBACK TO SAVEPOINT sw_id_retry")
                tx.cur.execute("RELEASE SAVEPOINT sw_id_retry")
                raise
            tx.cur.execute("ROLLBACK TO SAVEPOINT sw_id_retry")
            tx.cur.execute("RELEASE SAVEPOINT sw_id_retry")
            if isinstance(exc, ConstraintViolation):
                cname = exc.constraint or None
            else:
                cname = getattr(getattr(exc, "diag", None), "constraint_name", None)
            if cname in pk_constraints and attempt + 1 < max_attempts:
                continue
            if isinstance(exc, ConstraintViolation):
                raise
            raise ConstraintViolation(str(exc), sqlstate="23505", constraint=cname or "") from exc
        except Exception:
            tx.cur.execute("ROLLBACK TO SAVEPOINT sw_id_retry")
            tx.cur.execute("RELEASE SAVEPOINT sw_id_retry")
            raise
        tx.cur.execute("RELEASE SAVEPOINT sw_id_retry")
        return result
    raise ConstraintViolation("exceeded ops.new_id collision retry limit")


from . import (  # noqa: E402
    credentials,
    events,
    federation,
    lockout,
    ops,
    policy,
    roles,
    secrets,
    service_accounts,
    sessions,
    siem,
    signin,
    users,
)

__all__ = [
    "credentials",
    "events",
    "federation",
    "lockout",
    "ops",
    "policy",
    "roles",
    "secrets",
    "service_accounts",
    "sessions",
    "siem",
    "signin",
    "users",
]

