"""PostgreSQL repository for ops.note, ops.acme_account, and expired-flow cleanup."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from ..types import AcmeAccountRow
from . import _is_helper_writer, _pg_sql, _resolve_read_rel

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
