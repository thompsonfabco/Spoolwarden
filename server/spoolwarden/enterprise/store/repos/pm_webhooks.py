"""O42 in PostgreSQL: the print-management webhook store (`delivery.pm_webhook_*`, migrations 0055 and 0066).

Subscriptions, the delivery queue and its dead letters (one table, told apart by `status`), the per-owner dropped
counts, the seen idempotency tokens and the egress allowlist. Subscription secrets are in `ops.sealed_secret` under
store O42 (`forms.Sealed`), keyed by the subscription id. Times go in and come out as epoch seconds (float), as the
file store keeps them. Every function takes the transaction from `spoolwarden.moved_store.read()` or `write()`.

The owner's row in `pm_webhook_dropped` is also the lock the owner's count caps are checked under: `lock_owner`
first, then count and insert in the same transaction."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

QUEUED = ("queued", "retrying")  # statuses of a delivery still in the queue
DEAD_LETTER = "dead_letter"  # status of a delivery in the dead letters
_TIMES = frozenset({"created_at", "revoked_at", "next_attempt_at", "lease_until", "failed_at"})  # timestamptz columns


def at(seconds: float | None) -> datetime | None:
    """Epoch seconds as a timestamptz value (whole microseconds)."""
    return None if seconds is None else datetime.fromtimestamp(float(seconds), timezone.utc)


def seconds(value: datetime | None) -> float | None:
    """A timestamptz value as epoch seconds."""
    return None if value is None else value.timestamp()


def exact(value: float) -> float:
    """`value` as it comes back after a round trip through a timestamptz column."""
    return seconds(at(value))  # type: ignore[return-value]


def _rows(tx: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in tx.cur.description]
    out = []
    for row in tx.cur.fetchall():
        item = dict(zip(names, row))
        for column in _TIMES & item.keys():
            item[column] = seconds(item[column])
        out.append(item)
    return out


def _subscription(row: dict[str, Any]) -> dict[str, Any]:
    row["event_kinds"] = list(row["event_kinds"] or [])
    row["description"] = row["description"] or ""
    return row


def _delivery(row: dict[str, Any]) -> dict[str, Any]:
    row.pop("seq", None)
    return row


# ---- owner lock and dropped counts

def lock_owner(tx: Any, owner_id: str) -> None:
    """Hold the owner's row until the transaction ends; it is made (with no drops) when missing."""
    tx.cur.execute("INSERT INTO delivery.pm_webhook_dropped (owner_id) VALUES (%s) ON CONFLICT DO NOTHING", (owner_id,))
    tx.cur.execute("SELECT 1 FROM delivery.pm_webhook_dropped WHERE owner_id = %s FOR UPDATE", (owner_id,))


def add_dropped(tx: Any, owner_id: str, count: int) -> None:
    """Count `count` more evicted deliveries for the owner (its row is locked already)."""
    tx.cur.execute("UPDATE delivery.pm_webhook_dropped SET dropped = dropped + %s WHERE owner_id = %s", (count, owner_id))


def dropped(tx: Any, owner_id: str) -> int:
    tx.cur.execute("SELECT dropped FROM delivery.pm_webhook_dropped WHERE owner_id = %s", (owner_id,))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


# ---- egress allowlist

def egress(tx: Any) -> list[str]:
    """The allowlist, in the order Python's `sorted` gives (byte order, not the database's collation)."""
    tx.cur.execute('SELECT address FROM delivery.pm_webhook_egress ORDER BY address COLLATE "C"')
    return [row[0] for row in tx.cur.fetchall()]


def set_egress(tx: Any, hosts: Iterable[str]) -> None:
    """Replace the allowlist. The table lock keeps two replacements from mixing; readers are not held."""
    tx.cur.execute("LOCK TABLE delivery.pm_webhook_egress IN EXCLUSIVE MODE")
    tx.cur.execute("DELETE FROM delivery.pm_webhook_egress")
    tx.cur.executemany("INSERT INTO delivery.pm_webhook_egress (address) VALUES (%s)", [(h,) for h in hosts])


# ---- subscriptions

def subscription(tx: Any, subscription_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    if lock:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_subscription WHERE id = %s FOR UPDATE", (subscription_id,))
    else:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_subscription WHERE id = %s", (subscription_id,))
    rows = _rows(tx)
    return _subscription(rows[0]) if rows else None


def subscriptions(tx: Any, owner_id: str, *, active: bool = False) -> list[dict[str, Any]]:
    """The owner's subscriptions in the order they were made."""
    where = " AND revoked_at IS NULL" if active else ""
    statement = "SELECT * FROM delivery.pm_webhook_subscription WHERE owner_id = %s" + where + " ORDER BY created_at, id"
    tx.cur.execute(statement, (owner_id,))
    return [_subscription(row) for row in _rows(tx)]


def count_active(tx: Any, owner_id: str) -> int:
    tx.cur.execute("SELECT count(*) FROM delivery.pm_webhook_subscription WHERE owner_id = %s AND revoked_at IS NULL",
                   (owner_id,))
    return int(tx.cur.fetchone()[0])


def add_subscription(tx: Any, record: Mapping[str, Any]) -> None:
    tx.cur.execute(
        "INSERT INTO delivery.pm_webhook_subscription (id, owner_id, project_key, pool_id, url, event_kinds, description,"
        " secret_fingerprint, secret_sha256, created_at, revoked_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (record["id"], record["owner_id"], record["project_key"], record["pool_id"], record["url"],
         list(record["event_kinds"]), record["description"], record["secret_fingerprint"], record["secret_sha256"],
         at(record["created_at"]), at(record["revoked_at"])))


def revoke(tx: Any, subscription_id: str, now: float) -> None:
    """Mark it revoked; a subscription revoked before keeps its first time."""
    tx.cur.execute("UPDATE delivery.pm_webhook_subscription SET revoked_at = COALESCE(revoked_at, %s) WHERE id = %s",
                   (at(now), subscription_id))


# ---- deliveries

def delivery(tx: Any, delivery_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    if lock:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_delivery WHERE delivery_id = %s FOR UPDATE", (delivery_id,))
    else:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_delivery WHERE delivery_id = %s", (delivery_id,))
    rows = _rows(tx)
    return _delivery(rows[0]) if rows else None


def add_delivery(tx: Any, record: Mapping[str, Any]) -> None:
    """Queue a delivery; its `seq` puts it after every delivery queued before."""
    tx.cur.execute(
        "INSERT INTO delivery.pm_webhook_delivery (delivery_id, subscription_id, owner_id, event_kind, idempotency_key,"
        " body, attempt, status, last_error, last_status_code, created_at, next_attempt_at, failed_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (record["delivery_id"], record["subscription_id"], record["owner_id"], record["event_kind"],
         record["idempotency_key"], record["body"], record["attempt"], record["status"], record["last_error"],
         record["last_status_code"], at(record["created_at"]), at(record["next_attempt_at"]), at(record["failed_at"])))


def change_delivery(tx: Any, delivery_id: str, values: Mapping[str, Any]) -> int:
    """Set `values` (times as epoch seconds) on one delivery; how many rows changed."""
    from psycopg import sql

    sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(c)) for c in values)
    params = [at(v) if c in _TIMES else v for c, v in values.items()]
    statement = sql.SQL("UPDATE delivery.pm_webhook_delivery SET {} WHERE delivery_id = %s").format(sets)
    tx.cur.execute(statement, [*params, delivery_id])
    return tx.cur.rowcount


def delete_delivery(tx: Any, delivery_id: str) -> int:
    tx.cur.execute("DELETE FROM delivery.pm_webhook_delivery WHERE delivery_id = %s", (delivery_id,))
    return tx.cur.rowcount


def queued_count(tx: Any, subscription_id: str) -> int:
    tx.cur.execute("SELECT count(*) FROM delivery.pm_webhook_delivery WHERE subscription_id = %s AND status = ANY(%s)",
                   (subscription_id, list(QUEUED)))
    return int(tx.cur.fetchone()[0])


def dead_letters(tx: Any, owner_id: str, subscription_id: str | None = None) -> list[dict[str, Any]]:
    """The owner's dead letters in the order they failed (the order the cap evicts by)."""
    if subscription_id is None:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_delivery WHERE owner_id = %s AND status = %s"
                       " ORDER BY failed_at, seq", (owner_id, DEAD_LETTER))
    else:
        tx.cur.execute("SELECT * FROM delivery.pm_webhook_delivery WHERE owner_id = %s AND status = %s"
                       " AND subscription_id = %s ORDER BY failed_at, seq", (owner_id, DEAD_LETTER, subscription_id))
    return [_delivery(row) for row in _rows(tx)]


def purge_queued(tx: Any, subscription_id: str) -> int:
    """Drop the subscription's queued deliveries (its dead letters stay)."""
    tx.cur.execute("DELETE FROM delivery.pm_webhook_delivery WHERE subscription_id = %s AND status = ANY(%s)",
                   (subscription_id, list(QUEUED)))
    return tx.cur.rowcount


def purge_revoked(tx: Any) -> int:
    """Drop every queued delivery of a revoked subscription."""
    tx.cur.execute("DELETE FROM delivery.pm_webhook_delivery d USING delivery.pm_webhook_subscription s"
                   " WHERE s.id = d.subscription_id AND s.revoked_at IS NOT NULL AND d.status = ANY(%s)", (list(QUEUED),))
    return tx.cur.rowcount


def cap_queue(tx: Any, owner_id: str, keep: int) -> int:
    """Evict the owner's oldest queued deliveries beyond `keep`; how many went. The owner is locked already."""
    tx.cur.execute(
        "DELETE FROM delivery.pm_webhook_delivery WHERE delivery_id IN (SELECT delivery_id FROM delivery.pm_webhook_delivery"
        " WHERE owner_id = %s AND status = ANY(%s) ORDER BY seq DESC OFFSET %s)", (owner_id, list(QUEUED), keep))
    return tx.cur.rowcount


def cap_dead_letters(tx: Any, owner_id: str, keep: int) -> int:
    """Evict the owner's oldest dead letters beyond `keep`; how many went. The owner is locked already."""
    tx.cur.execute(
        "DELETE FROM delivery.pm_webhook_delivery WHERE delivery_id IN (SELECT delivery_id FROM delivery.pm_webhook_delivery"
        " WHERE owner_id = %s AND status = %s ORDER BY failed_at DESC, seq DESC OFFSET %s)", (owner_id, DEAD_LETTER, keep))
    return tx.cur.rowcount


def claim_due(tx: Any, *, now: float, lease_until: float, limit: int | None) -> list[dict[str, Any]]:
    """Lease up to `limit` (None: all) due queued deliveries of active subscriptions, in queue order. A delivery
    under another sender's unexpired lease is not due; rows another transaction holds are skipped, not waited for."""
    tx.cur.execute(
        "WITH picked AS MATERIALIZED (SELECT q.delivery_id FROM delivery.pm_webhook_delivery q"
        " JOIN delivery.pm_webhook_subscription s ON s.id = q.subscription_id"
        " WHERE q.status = ANY(%s) AND s.revoked_at IS NULL"
        " AND (q.next_attempt_at IS NULL OR q.next_attempt_at <= %s) AND (q.lease_until IS NULL OR q.lease_until <= %s)"
        " ORDER BY q.seq LIMIT %s FOR UPDATE OF q SKIP LOCKED)"
        " UPDATE delivery.pm_webhook_delivery d SET lease_until = %s FROM picked WHERE d.delivery_id = picked.delivery_id"
        " RETURNING d.*",
        (list(QUEUED), at(now), at(now), limit, at(lease_until)))
    rows = sorted(_rows(tx), key=lambda row: row["seq"])  # RETURNING has no order of its own
    return [_delivery(row) for row in rows]


# ---- seen idempotency tokens

def seen(tx: Any, owner_id: str, subscription_id: str, idempotency_key: str) -> bool:
    """True when this key was queued for the subscription before: a token kept, or a delivery still stored."""
    tx.cur.execute(
        "SELECT EXISTS (SELECT 1 FROM delivery.pm_webhook_seen WHERE owner_id = %s AND idempotency_key = %s)"
        " OR EXISTS (SELECT 1 FROM delivery.pm_webhook_delivery WHERE subscription_id = %s AND idempotency_key = %s)",
        (owner_id, f"{subscription_id}:{idempotency_key}", subscription_id, idempotency_key))
    return bool(tx.cur.fetchone()[0])


def record_seen(tx: Any, owner_id: str, subscription_id: str, idempotency_key: str, keep: int) -> None:
    """Keep the token; past `keep` tokens for the owner the oldest go. The owner is locked already."""
    tx.cur.execute("INSERT INTO delivery.pm_webhook_seen (owner_id, idempotency_key, seen_at)"
                   " VALUES (%s, %s, clock_timestamp()) ON CONFLICT DO NOTHING",
                   (owner_id, f"{subscription_id}:{idempotency_key}"))
    if tx.cur.rowcount:
        tx.cur.execute(
            "DELETE FROM delivery.pm_webhook_seen WHERE owner_id = %s AND idempotency_key IN (SELECT idempotency_key"
            " FROM delivery.pm_webhook_seen WHERE owner_id = %s ORDER BY seen_at DESC, idempotency_key DESC OFFSET %s)",
            (owner_id, owner_id, keep))
