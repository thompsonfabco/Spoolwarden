"""PostgreSQL event store repository (`audit.event`, `audit.chain_head`, `audit.condition`, `audit.kind`)."""
from __future__ import annotations

import atexit
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from ..types import ChainHeadRecord, ConditionRecord, EventRecord

if TYPE_CHECKING:
    from ..tx import Tx

log = logging.getLogger("spoolwarden.enterprise.store.repos.events")

DB_HIGH_NOTE = "db-high.xml"
_HIGH_NOTE_INTERVAL_S = 10.0
_PARTY_TEXT_MAX = 1000
_ZERO_HASH_BYTES = bytes(32)
_ZERO_HASH_HEX = "0" * 64
_BAD_CHARS = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

_HIGH_LOCK = threading.Lock()
_HIGH_LAST_WRITE_MONO: float = 0.0
_HIGH_PENDING: tuple | None = None              # the newest note the throttle held back, as `_write_high_note` takes it
_HIGH_TIMER: threading.Timer | None = None      # writes the held back note when the interval ends


def _require_utc(dt: datetime, name: str = "at") -> datetime:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")
    return dt.astimezone(timezone.utc)


def _clean_text(value: Any) -> str:
    return _BAD_CHARS.sub(" ", str(value))


def _truncate_party(value: Any) -> str:
    text = _clean_text("" if value is None else value)
    if len(text) <= _PARTY_TEXT_MAX:
        return text
    return text[: _PARTY_TEXT_MAX - 3] + "..."


def _to_bytes_opt(value: Any) -> bytes | None:
    if value is None:
        return None
    return bytes(value)


def _to_utc_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raise TypeError(f"Expected datetime, got {type(value).__name__}")


def reset_high_note_throttle() -> None:
    """Reset the in-process db-high.xml throttle state (used by tests)."""
    global _HIGH_LAST_WRITE_MONO, _HIGH_PENDING, _HIGH_TIMER
    with _HIGH_LOCK:
        _HIGH_LAST_WRITE_MONO = 0.0
        if _HIGH_TIMER is not None:
            _HIGH_TIMER.cancel()
        _HIGH_PENDING = _HIGH_TIMER = None


def flush_db_high_note() -> None:
    """Write the note the throttle held back, if any: when the interval ends and when the process does."""
    global _HIGH_PENDING, _HIGH_TIMER
    with _HIGH_LOCK:
        pending, _HIGH_PENDING = _HIGH_PENDING, None
        if _HIGH_TIMER is not None:
            _HIGH_TIMER.cancel()
            _HIGH_TIMER = None
    if pending is not None and pending[0].is_dir():
        folder, last_id, chain_id, chain_hash_hex, read_chain = pending
        write_db_high_note(last_id, chain_id=chain_id, chain_hash_hex=chain_hash_hex, force=True,
                           read_chain=read_chain, folder=folder)


atexit.register(flush_db_high_note)


def write_db_high_note(
    last_id: int,
    *,
    chain_id: int | None = None,
    chain_hash_hex: str | None = None,
    force: bool = False,
    read_chain: Callable[[], tuple[int, str] | None] | None = None,
    folder: Path | None = None,
) -> bool:
    """Write `events/db-high.xml` atomically at most once every 10 s (unless `force=True`). A note held back is written
    when the interval ends (`flush_db_high_note`), so that an unreachable switch off finds it as far as it is known.

    Never raises: a confined process (such as the root setup helper under ProtectSystem=strict)
    may not write to `/var/lib/filament-kit/events/`.
    """
    global _HIGH_LAST_WRITE_MONO, _HIGH_PENDING, _HIGH_TIMER
    now = time.monotonic()
    with _HIGH_LOCK:
        if (
            not force
            and _HIGH_LAST_WRITE_MONO > 0.0
            and (now - _HIGH_LAST_WRITE_MONO) < _HIGH_NOTE_INTERVAL_S
        ):
            try:
                from .... import events as events_mod

                _HIGH_PENDING = (events_mod.EventStore().root, last_id, chain_id, chain_hash_hex, read_chain)
                if _HIGH_TIMER is None:
                    _HIGH_TIMER = threading.Timer(_HIGH_LAST_WRITE_MONO + _HIGH_NOTE_INTERVAL_S - now,
                                                  flush_db_high_note)
                    _HIGH_TIMER.daemon = True
                    _HIGH_TIMER.start()
            except Exception:  # noqa: BLE001 - best-effort, like the note itself
                log.debug("events/%s not held back", DB_HIGH_NOTE, exc_info=True)
            return False
        _HIGH_LAST_WRITE_MONO = now
        _HIGH_PENDING = None

    # Resolve the optional anchor only for a publication, outside the throttle lock.
    if read_chain is not None:
        try:
            anchor = read_chain()
            if anchor is not None:
                chain_id, chain_hash_hex = anchor
        except Exception:
            log.debug("Committed chain unavailable for the high-water note", exc_info=True)

    try:
        from .... import events as events_mod

        file_store = events_mod.EventStore(folder)
        # Only the store can compare with the latest on-disk note under its writer lock.
        new_id = int(last_id)
        new_chain_id, new_hash = 0, _ZERO_HASH_HEX
        if (chain_id is not None and 0 < chain_id <= new_id and chain_hash_hex
                and chain_hash_hex != _ZERO_HASH_HEX and re.fullmatch(r"[0-9a-f]{64}", chain_hash_hex)):
            new_chain_id, new_hash = chain_id, chain_hash_hex
        el = ET.Element(
            "db-high",
            {
                "version": "1",
                "id": str(new_id),
                "chain-id": str(new_chain_id),
                "hash": new_hash,
            },
        )
        file_store.write_note(DB_HIGH_NOTE, el)
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort high-water note
        log.debug("events/%s not updated: %s", DB_HIGH_NOTE, exc)
        return False


def _has_direct_select(tx: Tx, qualified: str) -> bool:
    if "." not in qualified:
        return False
    schema, table = qualified.split(".", 1)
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


def _is_auditor_context(tx: Tx) -> bool:
    try:
        tx.cur.execute("SELECT ctx.at_least('auditor', NULL)")
        row = tx.cur.fetchone()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001 - no ctx privilege or no context
        return False


def _resolve_relation(tx: Tx, base_schema: str, table: str, *, prefer_auditor: bool | None = None) -> tuple[str, str]:
    """Return `(schema, table)` readable by the current DB role (direct table for helper/owner, view for service_r)."""
    if _has_direct_select(tx, f"{base_schema}.{table}"):
        return base_schema, table
    auditor = _is_auditor_context(tx) if prefer_auditor is None else prefer_auditor
    candidates = ("v_auditor", "v_admin", "v_self") if auditor else ("v_self", "v_auditor")
    for schema in candidates:
        if _has_direct_select(tx, f"{schema}.{table}"):
            return schema, table
    return base_schema, table


def _event_relation(tx: Tx) -> tuple[str, str]:
    """Where the events are read: a role with no direct grant (the service's feeds: Hub, Kit API, phone web app,
    EventsLoop) reads `v_auditor.event` when the context is at auditor level and `v_self.event` (non-security events)
    otherwise, never another view; only the root helper's and owner's direct readers use `audit.event` itself."""
    if _has_direct_select(tx, "audit.event"):
        return "audit", "event"
    return ("v_auditor", "event") if _is_auditor_context(tx) else ("v_self", "event")


def _relation_columns(tx: Tx, schema: str, table: str) -> set[str]:
    tx.cur.execute(
        "SELECT a.attname "
        "FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped",
        (schema, table),
    )
    return {str(r[0]) for r in tx.cur.fetchall()}


def _event_select_exprs(cols: set[str]):
    from psycopg import sql

    specs = (
        ("id", "0::bigint"),
        ("stored_at", "at"),
        ("at", "stored_at"),
        ("kind", "''::text"),
        ("severity", "'info'::text"),
        ("subject_type", "''::text"),
        ("subject_id", "''::text"),
        ("subject_name", "''::text"),
        ("actor_type", "''::text"),
        ("actor_id", "''::text"),
        ("actor_name", "''::text"),
        ("actor_user_id", "NULL::text"),
        ("condition_key", "NULL::text"),
        ("condition_state", "NULL::text"),
        ("undo_of", "NULL::bigint"),
        ("security", "false"),
        ("value_names", "'{}'::text[]"),
        ("value_values", "'{}'::text[]"),
        ("chain_version", "2::smallint"),
        ("prev_hash", "NULL::bytea"),
        ("hash", "NULL::bytea"),
        ("written_by", "NULL::name"),
    )
    exprs = []
    for name, fallback in specs:
        if name in cols:
            exprs.append(sql.Identifier(name))
        else:
            exprs.append(sql.SQL(fallback))
    return sql.SQL(", ").join(exprs)


def _row_to_event_record(row: tuple[Any, ...]) -> EventRecord:
    names = list(row[16] or ())
    values = list(row[17] or ())
    return EventRecord(
        id=int(row[0]),
        stored_at=_to_utc_dt(row[1]),
        at=_to_utc_dt(row[2]),
        kind=str(row[3]),
        severity=str(row[4]),
        subject_type=str(row[5]),
        subject_id=str(row[6] or ""),
        subject_name=str(row[7] or ""),
        actor_type=str(row[8]),
        actor_id=str(row[9] or ""),
        actor_name=str(row[10] or ""),
        actor_user_id=str(row[11]) if row[11] is not None else None,
        condition_key=str(row[12]) if row[12] is not None else None,
        condition_state=row[13] if row[13] in ("raised", "cleared", "clear_refused") else None,
        undo_of=int(row[14]) if row[14] is not None else None,
        security=bool(row[15]),
        values={str(k): str(v) for k, v in zip(names, values)},
        chain_version=int(row[18]),
        prev_hash=_to_bytes_opt(row[19]),
        hash=_to_bytes_opt(row[20]),
        written_by=str(row[21]) if row[21] is not None else None,
    )


def append_via_api(
    tx: Tx,
    *,
    at: datetime,
    kind: str,
    severity: str,
    subject: tuple[str, str, str],
    actor: tuple[str, str, str],
    condition: tuple[str, Literal["raised", "cleared"]] | None = None,
    undo_of: int | None = None,
    data: dict[str, Any] | None = None,
    spool_id: UUID | None = None,
) -> int | None:
    """Append one event via `api.event_append`, truncating subject/actor text at 1,000 chars and stripping
    XML-illegal control characters. Returns the assigned event id, or None on duplicate `spool_id`."""
    at_utc = _require_utc(at, "at")
    if kind.startswith("extension."):
        # The database owner must seed each reviewed operational kind via a
        # migration. Never let a service writer add or reclassify audit kinds.
        from .... import event_kinds

        spec = event_kinds.get(kind)
        if (spec is None or not spec.emitted or event_kinds.is_security(kind)
                or condition is not None or severity not in spec.severities
                or set(data or {}) - set(spec.values)
                or kind_security(tx, (kind,)).get(kind) is not False):
            raise ValueError("extension event kind is not provisioned as operational")
    if len(subject) != 3:
        raise ValueError("subject must be a (type, id, name) 3-tuple")
    if len(actor) != 3:
        raise ValueError("actor must be a (type, id, name) 3-tuple")
    subj_arr = [_clean_text(subject[0]), _truncate_party(subject[1]), _truncate_party(subject[2])]
    act_arr = [_clean_text(actor[0]), _truncate_party(actor[1]), _truncate_party(actor[2])]

    cond_arr: list[str] | None = None
    if condition is not None:
        if len(condition) != 2 or condition[1] not in ("raised", "cleared"):
            raise ValueError("condition must be (key, 'raised' | 'cleared')")
        cond_arr = [_clean_text(condition[0]), condition[1]]

    names: list[str] = []
    values: list[str] = []
    for k, v in (data or {}).items():
        if v is None:
            continue
        names.append(str(k))
        values.append(_clean_text(v))

    tx.cur.execute(
        "SELECT api.event_append(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            at_utc,
            str(kind),
            str(severity),
            subj_arr,
            act_arr,
            cond_arr,
            int(undo_of) if undo_of is not None else None,
            names,
            values,
            spool_id,
        ),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    event_id = int(row[0])

    tx._high_note = event_id
    return event_id


def kind_security(tx: Tx, kinds: list[str] | tuple[str, ...]) -> dict[str, bool]:
    """Query `api.kind_security` for the security classification of `kinds`."""
    kind_list = [str(k) for k in kinds]
    if not kind_list:
        return {}
    tx.cur.execute("SELECT name, security FROM api.kind_security(%s)", (kind_list,))
    return {str(name): bool(sec) for name, sec in tx.cur.fetchall()}


def read(
    tx: Tx,
    *,
    since_id: int = 0,
    before_id: int | None = None,
    kinds: tuple[str, ...] = (),
    limit: int = 200,
    order: Literal["asc", "desc"] = "asc",
) -> list[EventRecord]:
    """Read events from the relation `_event_relation` names for this context."""
    from psycopg import sql

    if order not in ("asc", "desc"):
        raise ValueError("order must be 'asc' or 'desc'")
    limit = max(int(limit), 1)
    schema, table = _event_relation(tx)
    if order == "desc" and schema != "audit":
        # the view's newest-first companion: a security-barrier view is not flattened, so only a view in that
        # order walks the id index backwards (render.EVENT_NEWEST_VIEW)
        table = "event_newest"
    cols = _relation_columns(tx, schema, table)
    select_list = _event_select_exprs(cols)

    clauses = []
    params: list[Any] = []
    if since_id > 0:
        clauses.append(sql.SQL("id > %s"))
        params.append(int(since_id))
    if before_id is not None:
        clauses.append(sql.SQL("id < %s"))
        params.append(int(before_id))
    if kinds:
        exact = [str(k) for k in kinds if k and not str(k).endswith(".")]
        prefixes = [str(k) for k in kinds if k and str(k).endswith(".")]
        if exact and prefixes:
            clauses.append(
                sql.SQL(
                    "(kind = ANY(%s) OR EXISTS (SELECT 1 FROM unnest(%s::text[]) AS p WHERE starts_with(kind, p)))"
                )
            )
            params.extend([exact, prefixes])
        elif exact:
            clauses.append(sql.SQL("kind = ANY(%s)"))
            params.append(exact)
        elif prefixes:
            clauses.append(sql.SQL("EXISTS (SELECT 1 FROM unnest(%s::text[]) AS p WHERE starts_with(kind, p))"))
            params.append(prefixes)

    where_sql = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("")
    order_sql = sql.SQL(" ORDER BY id ASC LIMIT %s") if order == "asc" else sql.SQL(" ORDER BY id DESC LIMIT %s")
    params.append(limit)

    stmt = (
        sql.SQL("SELECT ")
        + select_list
        + sql.SQL(" FROM ")
        + sql.Identifier(schema, table)
        + where_sql
        + order_sql
    )
    tx.cur.execute(stmt, tuple(params))
    return [_row_to_event_record(r) for r in tx.cur.fetchall()]


def get_by_id(tx: Tx, event_id: int) -> EventRecord | None:
    """Return one event by id, or None if not found or not visible in this context."""
    from psycopg import sql

    schema, table = _event_relation(tx)
    cols = _relation_columns(tx, schema, table)
    select_list = _event_select_exprs(cols)
    stmt = (
        sql.SQL("SELECT ")
        + select_list
        + sql.SQL(" FROM ")
        + sql.Identifier(schema, table)
        + sql.SQL(" WHERE id = %s LIMIT 1")
    )
    tx.cur.execute(stmt, (int(event_id),))
    row = tx.cur.fetchone()
    return _row_to_event_record(row) if row is not None else None


def oldest_id(tx: Tx) -> int:
    """Return the lowest event id currently stored, or 0 when empty."""
    from psycopg import sql

    schema, table = _event_relation(tx)
    stmt = sql.SQL("SELECT min(id) FROM ") + sql.Identifier(schema, table)
    tx.cur.execute(stmt)
    row = tx.cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def ids_between(tx: Tx, first: int, last: int) -> set[int]:
    """The ids of the events in the table from `first` to `last`."""
    tx.cur.execute("SELECT id FROM audit.event WHERE id BETWEEN %s AND %s", (first, last))
    return {row[0] for row in tx.cur.fetchall()}


def waiting_payloads(tx: Tx, run_id: Any) -> list[str]:
    """The payloads of an import run's events that wait to enter the event table."""
    tx.cur.execute("SELECT payload FROM sw_meta.import_pending WHERE run_id = %s AND target_table = 'audit.event'",
                   (run_id,))
    return [payload for (payload,) in tx.cur.fetchall()]


def chain_named_by_head(connection: Any) -> tuple[int, str] | None:
    """(chain id, last hash as hex) of the event chain, on an import's own connection; None with no chain head."""
    row = connection.execute("SELECT chain_id, chain_hash FROM audit.chain_head").fetchone()
    return None if row is None else (int(row[0]), bytes(row[1]).hex())


def chain_head(tx: Tx) -> ChainHeadRecord:
    """Return the current `audit.chain_head` row."""
    from psycopg import sql

    schema, table = _resolve_relation(tx, "audit", "chain_head")
    stmt = (
        sql.SQL("SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash FROM ")
        + sql.Identifier(schema, table)
        + sql.SQL(" LIMIT 1")
    )
    tx.cur.execute(stmt)
    row = tx.cur.fetchone()
    if row is None:
        return ChainHeadRecord(
            last_id=0,
            chain_id=0,
            chain_hash=_ZERO_HASH_BYTES,
            pruned_below=0,
            pruned_anchor_hash=None,
        )
    return ChainHeadRecord(
        last_id=int(row[0]),
        chain_id=int(row[1]),
        chain_hash=bytes(row[2]),
        pruned_below=int(row[3]),
        pruned_anchor_hash=_to_bytes_opt(row[4]),
    )


def prune_log_entries(tx: Tx) -> list[tuple[datetime, str, int]]:
    """Every `audit.prune_log` row as `(at, partition_name, below_id)`, oldest first: what a verifier matches against
    the chained `audit.pruned` events."""
    from psycopg import sql

    schema, table = _resolve_relation(tx, "audit", "prune_log")
    stmt = (
        sql.SQL("SELECT at, partition_name, below_id FROM ")
        + sql.Identifier(schema, table)
        + sql.SQL(" ORDER BY id")
    )
    tx.cur.execute(stmt)
    return [(_to_utc_dt(r[0]), str(r[1]), int(r[2])) for r in tx.cur.fetchall()]


def chain_starts(tx: Tx) -> dict[str, int]:
    """`audit.chain_start` as `{kind: from_id}`: below it an unhashed event of that kind is outside the chain."""
    from psycopg import sql

    schema, table = _resolve_relation(tx, "audit", "chain_start")
    stmt = sql.SQL("SELECT kind, from_id FROM {}").format(sql.Identifier(schema, table))
    tx.cur.execute(stmt)
    return {str(r[0]): int(r[1]) for r in tx.cur.fetchall()}


def conditions(tx: Tx) -> list[ConditionRecord]:
    """Return all currently raised conditions ordered by `event_id` ascending."""
    from psycopg import sql

    schema, table = _resolve_relation(tx, "audit", "condition")
    stmt = (
        sql.SQL(
            "SELECT key, state, event_id, event_at, event_kind, event_severity, "
            "subject_type, subject_id, subject_name, actor_type, actor_id, actor_name, "
            "value_names, value_values FROM "
        )
        + sql.Identifier(schema, table)
        + sql.SQL(" ORDER BY event_id ASC")
    )
    tx.cur.execute(stmt)
    out: list[ConditionRecord] = []
    for row in tx.cur.fetchall():
        names = list(row[12] or ())
        values = list(row[13] or ())
        out.append(
            ConditionRecord(
                key=str(row[0]),
                state=row[1] if row[1] in ("raised", "cleared") else "raised",
                event_id=int(row[2]),
                event_at=_to_utc_dt(row[3]),
                event_kind=str(row[4]),
                event_severity=str(row[5]),
                subject_type=str(row[6]),
                subject_id=str(row[7] or ""),
                subject_name=str(row[8] or ""),
                actor_type=str(row[9]),
                actor_id=str(row[10] or ""),
                actor_name=str(row[11] or ""),
                values={str(k): str(v) for k, v in zip(names, values)},
            )
        )
    return out
