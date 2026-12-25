"""Verify the PostgreSQL target in the caller's transaction without changing its role or privileges."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ... import datastore_mode as dm


@dataclass(frozen=True)
class VerifiedTarget:
    """One live observation, for use only with the connection that supplied it."""

    mode: str                         # Mode in which this connection was checked.
    database_name: str                # Database actually selected by PostgreSQL.
    system_identifier: str | None     # Cluster identifier when the connected role can read it.
    cutover_id: str | None            # Installation binding, absent before cutover.
    generation: int | None            # Generation of the binding observed on this connection.
    epoch: int | None                 # High-water mark seen in the caller's snapshot.

    def require_current(self, state: dm.ModeState) -> None:
        """Recheck a held observation against the latest record before using it."""
        if not state.ok:
            raise state.refusal()
        if self.mode == state.mode == dm.LEGACY_SPLIT:
            return
        rec = state.record
        if (self.mode != dm.ENTERPRISE_PG or state.mode != self.mode or rec is None
                or not self.database_name or self.database_name != rec.database_name
                or (self.system_identifier is not None and self.system_identifier != rec.system_identifier)
                or not self.cutover_id or self.cutover_id != rec.cutover_id
                or self.generation != rec.generation or self.epoch is None or self.epoch < 1):
            raise dm.DatastoreRefused("identity_mismatch", mode=state.mode)
        if self.epoch < rec.epoch:
            raise dm.DatastoreRefused("stale_dataset", mode=state.mode)


def _server_identity(cursor: Any) -> tuple[str, str | None]:
    """(database name, cluster identifier or None): neither can change while a connection lives."""
    cursor.execute(
        "SELECT pg_catalog.current_database(), pg_catalog.has_function_privilege("
        "pg_catalog.to_regprocedure('pg_catalog.pg_control_system()'), 'EXECUTE')"
    )
    database, can_read_system = cursor.fetchone()
    system = None
    if can_read_system:
        cursor.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
        system = cursor.fetchone()[0]
    return database, system


def _bound_target(cursor: Any, state: dm.ModeState, identity: tuple[str, str | None] | None = None,
                  rows: list | None = None) -> VerifiedTarget:
    """`identity` and `rows`: what this connection already answered; None asks now."""
    try:
        database, system = identity if identity is not None else _server_identity(cursor)
        if rows is None:
            cursor.execute("SELECT singleton_id, cutover_id, generation, epoch FROM sw_meta.datastore_singleton LIMIT 2")
            rows = cursor.fetchall()
    except Exception as exc:
        # A missing table is a pre-cutover database. Preserve genuine connection failures as outages.
        code = getattr(exc, "sqlstate", None)
        if code in ("42P01", "3F000"):
            raise dm.DatastoreRefused("identity_mismatch", "missing cutover table", mode=state.mode) from exc
        if code in ("42501", "42703"):
            raise dm.DatastoreRefused("cutover_unreadable", mode=state.mode) from exc
        raise
    if len(rows) != 1 or rows[0][0] != 1:
        raise dm.DatastoreRefused("identity_mismatch", "expected one cutover row", mode=state.mode)
    _, cutover, generation, epoch = rows[0]
    target = VerifiedTarget(state.mode, database, system, cutover, generation, epoch)
    target.require_current(state)
    return target


def verify_target(cursor: Any, *, holder: dm.TransitionLock | None = None) -> VerifiedTarget:
    """Check a live destination in the caller's snapshot, including an explicit dump or drain target. `holder` is the
    conversion's transition lock: under MIGRATING a split installation's database is still the split one."""
    state = dm.guard_store(dm.GUARD_GENERIC, backend="postgresql", holder=holder)
    converting = state.mode == dm.MIGRATING and state.record is not None and state.record.earlier_mode == dm.LEGACY_SPLIT
    if converting or state.mode == dm.LEGACY_SPLIT:
        cursor.execute("SELECT pg_catalog.current_database()")
        return VerifiedTarget(dm.LEGACY_SPLIT, cursor.fetchone()[0], None, None, None, None)
    return _bound_target(cursor, state)


def check_binding(cursor: Any) -> None:
    """Pool checks already proved liveness. Split installations have no singleton to query. The database's name and
    cluster are asked once per connection (kept on it); the cutover row is read on every checkout, by the pool's check
    when it ran (`sw_binding_rows`), else here. A refusal from either is asked again, both, before it stands."""
    state = dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")
    conn = getattr(cursor, "connection", None)
    rows = getattr(conn, "sw_binding_rows", None)
    if isinstance(rows, list):
        conn.sw_binding_rows = None    # one checkout's answer, used once
    else:
        rows = None
    if state.mode != dm.ENTERPRISE_PG:
        return
    identity = getattr(conn, "sw_identity", None)
    if not isinstance(identity, tuple):
        identity = None
    if identity is not None or rows is not None:
        try:
            target = _bound_target(cursor, state, identity, rows)
        except dm.DatastoreRefused as refusal:
            if refusal.__cause__ is not None:
                raise    # a statement failed: it was asked now, and the transaction takes no other
            # else the record may have moved since the row was read: ask everything now
        else:
            if conn is not None:
                conn.sw_identity = (target.database_name, target.system_identifier)
            return
    if conn is not None:
        conn.sw_identity = None
    target = _bound_target(cursor, state)
    if conn is not None:
        conn.sw_identity = (target.database_name, target.system_identifier)
