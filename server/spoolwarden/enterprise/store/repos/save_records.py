"""The Hub's records of saves in PostgreSQL: `intake.save_record` (migration 0078).

Used by `spoolwarden.inventory.save_records` in ENTERPRISE_PG only, which alone says what a record is. Every function takes
the transaction of `spoolwarden.moved_store.read()` or `write()`."""
from __future__ import annotations

from typing import Any


def put(tx: Any, key: str, record: bytes, reserved: bool) -> None:
    tx.cur.execute(
        "INSERT INTO intake.save_record (key, record, reserved) VALUES (%s, %s, %s)"
        " ON CONFLICT (key) DO UPDATE SET record = excluded.record, reserved = excluded.reserved", (key, record, reserved))


def record(tx: Any, key: str) -> bytes | None:
    tx.cur.execute("SELECT record FROM intake.save_record WHERE key = %s", (key,))
    row = tx.cur.fetchone()
    return None if row is None or row[0] is None else bytes(row[0])


def delete(tx: Any, key: str) -> None:
    """Forget the record of a save. A row that says a save was finished or damaged stays, without a record."""
    tx.cur.execute("DELETE FROM intake.save_record WHERE key = %s AND NOT finished AND aside IS NULL", (key,))
    tx.cur.execute("UPDATE intake.save_record SET record = NULL, reserved = false WHERE key = %s", (key,))


def set_aside(tx: Any, key: str) -> None:
    tx.cur.execute("UPDATE intake.save_record SET aside = record, record = NULL, reserved = false"
                   " WHERE key = %s AND record IS NOT NULL", (key,))


def finish(tx: Any, keys: list[str]) -> None:
    tx.cur.execute("UPDATE intake.save_record SET finished = true, record = NULL, reserved = false"
                   " WHERE key = ANY(%s)", (keys,))


def finished(tx: Any, key: str) -> bool:
    tx.cur.execute("SELECT 1 FROM intake.save_record WHERE key = %s AND finished", (key,))
    return tx.cur.fetchone() is not None


def keys(tx: Any) -> list[str]:
    tx.cur.execute("SELECT key FROM intake.save_record WHERE record IS NOT NULL")
    return [row[0] for row in tx.cur.fetchall()]


def reserved(tx: Any) -> list[str]:
    tx.cur.execute("SELECT key FROM intake.save_record WHERE reserved")
    return [row[0] for row in tx.cur.fetchall()]


def asides(tx: Any) -> list[str]:
    tx.cur.execute("SELECT key FROM intake.save_record WHERE aside IS NOT NULL")
    return [row[0] for row in tx.cur.fetchall()]
