"""The Hub's keyed requests (ops.inventory_outbox), in a transaction the caller owns. The row is committed before the
request leaves, so a request with no answer is sent again under the same key."""
from __future__ import annotations


def add(cursor, row: dict) -> tuple[str, str]:
    """Keep the request and who asked for it (`requested_by`); the (digest, dataset id) kept under
    this key, which the caller compares with its own. The same
    request kept again after it ended as refused (withdrawn, or refused by the service) is pending again."""
    cursor.execute(
        "INSERT INTO ops.inventory_outbox (operation_id, producer, method, path, request_body, request_digest,"
        " dataset_id, requested_by) VALUES (%(operation_id)s, %(producer)s, %(method)s, %(path)s, %(request_body)s,"
        " %(request_digest)s, %(dataset_id)s, %(requested_by)s) ON CONFLICT (producer, operation_id) DO UPDATE"
        " SET state = 'pending', updated_at = clock_timestamp(), requested_by = CASE WHEN EXCLUDED.requested_by ="
        " EXCLUDED.producer THEN coalesce(ops.inventory_outbox.requested_by, EXCLUDED.requested_by)"  # a retry by the Hub
        " ELSE EXCLUDED.requested_by END"                                                             # keeps who asked
        " WHERE ops.inventory_outbox.state = 'refused'"
        " AND ops.inventory_outbox.request_digest = EXCLUDED.request_digest"
        " AND ops.inventory_outbox.dataset_id = EXCLUDED.dataset_id", row)    # kept again: pending again (a
    # withdrawn request the owner then wants sent stays due over a restart until it has a clear answer)
    cursor.execute("SELECT request_digest, dataset_id FROM ops.inventory_outbox"
                   " WHERE producer = %(producer)s AND operation_id = %(operation_id)s", row)
    return tuple(cursor.fetchone())


def settle(cursor, producer: str, operation_id: str, state: str) -> None:
    cursor.execute("UPDATE ops.inventory_outbox SET state = %s, updated_at = clock_timestamp()"
                   " WHERE producer = %s AND operation_id = %s", (state, producer, operation_id))


def withdraw(cursor, producer: str, operation_id: str) -> bool:
    """A pending request ends as refused; False when it is not pending (it was answered meanwhile)."""
    cursor.execute("UPDATE ops.inventory_outbox SET state = 'refused', updated_at = clock_timestamp()"
                   " WHERE producer = %s AND operation_id = %s AND state = 'pending'", (producer, operation_id))
    return cursor.rowcount == 1


def pending(cursor, dataset_id: str) -> list[tuple]:
    """(producer, operation id, method, path, body) of each unanswered request for this inventory, oldest first."""
    cursor.execute("SELECT producer, operation_id, method, path, request_body FROM ops.inventory_outbox"
                   " WHERE state = 'pending' AND not_sent_at IS NULL AND dataset_id = %s ORDER BY created_at", (dataset_id,))
    return cursor.fetchall()


def set_aside(cursor, dataset_id: str) -> None:
    """Mark what is still pending for another inventory as not to be sent."""
    cursor.execute("UPDATE ops.inventory_outbox SET not_sent_at = clock_timestamp()"
                   " WHERE state = 'pending' AND not_sent_at IS NULL AND dataset_id <> %s", (dataset_id,))


def set_aside_all(cursor) -> int:
    """Mark everything still pending as not to be sent; how many."""
    cursor.execute("UPDATE ops.inventory_outbox SET not_sent_at = clock_timestamp()"
                   " WHERE state = 'pending' AND not_sent_at IS NULL")
    return cursor.rowcount


def not_sent_count(cursor) -> int:
    cursor.execute("SELECT count(*) FROM ops.inventory_outbox WHERE not_sent_at IS NOT NULL AND seen_at IS NULL")
    return cursor.fetchone()[0]


def mark_seen(cursor) -> None:
    cursor.execute("UPDATE ops.inventory_outbox SET seen_at = clock_timestamp()"
                   " WHERE not_sent_at IS NOT NULL AND seen_at IS NULL")


def kept(cursor, producer: str, operation_id: str) -> tuple | None:
    """(method, path, body, state, dataset id, whether it was set aside as not to be sent) of the request kept under
    this key, None when none is."""
    cursor.execute("SELECT method, path, request_body, state, dataset_id, not_sent_at IS NOT NULL"
                   " FROM ops.inventory_outbox"
                   " WHERE producer = %s AND operation_id = %s", (producer, operation_id))
    return cursor.fetchone()
