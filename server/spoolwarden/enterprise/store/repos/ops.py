"""PostgreSQL repository for ops.note, ops.ldap_sync_snapshot, ops.acme_account, and expired-flow cleanup."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from ..types import AcmeAccountRow
from . import _can_select, _is_helper_writer, _pg_sql, _resolve_read_rel

if TYPE_CHECKING:
    from ..tx import Tx


def note_set(tx: Tx, name: str, value: str) -> None:
    """Upsert an operational note directly as helper_w or via api.note_set. Handle: W / HW."""
    if _is_helper_writer(tx):
        tx.cur.execute(
            "INSERT INTO ops.note (name, at, value) "
            "VALUES (%s, statement_timestamp(), %s) "
            "ON CONFLICT (name) DO UPDATE "
            "SET at = EXCLUDED.at, value = EXCLUDED.value",
            (name, "" if value is None else str(value)),
        )
        return
    tx.cur.execute("SELECT api.note_set(%s, %s)", (name, value))


def note_get(tx: Tx, name: str) -> tuple[datetime, str] | None:
    """Fetch an operational note (at, value). Consistency: R(lagging) / HR."""
    sql = _pg_sql()
    rel = _resolve_read_rel(tx, "ops", "note", levels=("admin", "self"))
    if rel is None:
        return None
    schema, table, _ = rel
    query = sql.Composed([
        sql.SQL("SELECT at, value FROM "),
        sql.Identifier(schema, table),
        sql.SQL(" WHERE name = %s"),
    ])
    tx.cur.execute(query, (name,))
    row = tx.cur.fetchone()
    if row is None:
        return None
    return row[0], str(row[1] or "")


@dataclass(frozen=True)
class LdapSyncSnapshotRow:
    """The stopped LDAP sync pass's gone-entry snapshot (ops.ldap_sync_snapshot)."""

    pass_id: str
    server: str
    checked_count: int
    gone_user_ids: tuple[str, ...]
    taken_at: datetime
    expires_at: datetime


def ldap_snapshot_put(
    tx: Tx,
    *,
    pass_id: str,
    server: str,
    checked_count: int,
    gone_user_ids: list[str] | tuple[str, ...],
    ttl_s: int,
) -> None:
    """Replace the pending snapshot (helper_w directly, else api.ldap_snapshot_put, task ldap_sync). Handle: W / HW."""
    ids = [str(x) for x in gone_user_ids]
    if _is_helper_writer(tx):
        tx.cur.execute(
            "INSERT INTO ops.ldap_sync_snapshot "
            "  (singleton, pass_id, server, checked_count, gone_user_ids, taken_at, expires_at) "
            "VALUES (true, %s, %s, %s, %s, statement_timestamp(), "
            "        statement_timestamp() + make_interval(secs => %s)) "
            "ON CONFLICT (singleton) DO UPDATE SET "
            "  pass_id = EXCLUDED.pass_id, server = EXCLUDED.server, checked_count = EXCLUDED.checked_count, "
            "  gone_user_ids = EXCLUDED.gone_user_ids, taken_at = EXCLUDED.taken_at, "
            "  expires_at = EXCLUDED.expires_at",
            (pass_id, server or "", int(checked_count), ids, int(ttl_s)),
        )
        return
    tx.cur.execute(
        "SELECT api.ldap_snapshot_put(%s, %s, %s, %s, %s)",
        (pass_id, server or "", int(checked_count), ids, int(ttl_s)),
    )


def ldap_snapshot_get(tx: Tx) -> LdapSyncSnapshotRow | None:
    """The pending, unexpired snapshot (helper roles directly, else api.ldap_snapshot_get, task ldap_sync)."""
    if _can_select(tx, "ops.ldap_sync_snapshot"):
        tx.cur.execute(
            "SELECT pass_id, server, checked_count, gone_user_ids, taken_at, expires_at "
            "FROM ops.ldap_sync_snapshot WHERE singleton AND expires_at > statement_timestamp()"
        )
    else:
        tx.cur.execute(
            "SELECT pass_id, server, checked_count, gone_user_ids, taken_at, expires_at "
            "FROM api.ldap_snapshot_get()"
        )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return LdapSyncSnapshotRow(
        pass_id=str(row[0]),
        server=str(row[1] or ""),
        checked_count=int(row[2]),
        gone_user_ids=tuple(str(x) for x in (row[3] or ())),
        taken_at=row[4],
        expires_at=row[5],
    )


def ldap_snapshot_clear(tx: Tx) -> None:
    """Remove the pending snapshot (helper_w directly, else api.ldap_snapshot_clear, task ldap_sync). Handle: W / HW."""
    if _is_helper_writer(tx):
        tx.cur.execute("DELETE FROM ops.ldap_sync_snapshot WHERE singleton")
        return
    tx.cur.execute("SELECT api.ldap_snapshot_clear()")


def acme_account_get(tx: Tx, directory_url: str) -> AcmeAccountRow | None:
    """Fetch an ACME account record via api.acme_account_get. Handle: W."""
    tx.cur.execute(
        "SELECT account_url, key_enc, created_at FROM api.acme_account_get(%s)",
        (directory_url,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return AcmeAccountRow(
        directory_url=directory_url,
        account_url=str(row[0] or ""),
        key_enc=str(row[1]),
        created_at=row[2],
    )


def acme_account_put(
    tx: Tx,
    directory_url: str,
    account_url: str,
    key_enc: str,
    *,
    generation: int | None = None,
) -> None:
    """Upsert an ACME account record via api.acme_account_put. Handle: W."""
    tx.cur.execute(
        "SELECT api.acme_account_put(%s, %s, %s, %s)",
        (directory_url, account_url, key_enc, generation),
    )


def cleanup_expired_flows(tx: Tx, *, limit: int = 1000) -> int:
    """Delete a bounded batch of expired sessions/flows/claims via api.cleanup_expired_flows. Handle: W / HW."""
    tx.cur.execute("SELECT api.cleanup_expired_flows(%s)", (int(limit),))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def drop_follow_batch(tx: Tx) -> None:
    """Remove the follow queue's applied batch (I19): the rows that carry a batch number."""
    tx.cur.execute("DELETE FROM ops.follow_queue WHERE batch_id IS NOT NULL")
