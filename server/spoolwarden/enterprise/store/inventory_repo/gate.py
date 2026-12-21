"""One write transaction of the inventory, admitted by the `inventory.write_gate` row.

A writer holds a shared lock on the row until it commits, so a maintenance window waits for the writers before it and
no write starts inside one. Writers do not exclude each other here: they lock the rows they change.
"""
from __future__ import annotations

from contextlib import contextmanager

from spoolwarden.inventory_client import MAINTENANCE_CODE, InventoryError

LOCK_TIMEOUT = "5s"  # longest a statement of a write waits for a lock before the write is refused


def _busy() -> InventoryError:
    return InventoryError("Inventory maintenance is in progress", 503, {"code": MAINTENANCE_CODE})


def admit(cursor) -> None:
    """Lock the gate row for this transaction; InventoryError 503 while a window is open or cannot be read."""
    cursor.execute("SELECT set_config('lock_timeout', %s, true)", (LOCK_TIMEOUT,))
    cursor.execute("SELECT state FROM inventory.write_gate FOR SHARE")
    row = cursor.fetchone()
    if row is None:
        raise _busy()       # a missing row is maintenance, never idle
    if row[0] == "idle":
        return
    # the clock is read after the lock: a window that ran out admits writers again, one without an end does not
    cursor.execute("SELECT expires <= clock_timestamp() FROM inventory.write_gate")
    if cursor.fetchone()[0] is not True:
        raise _busy()


@contextmanager
def write_transaction(connection):
    """Commit on a normal exit, roll back otherwise."""
    connection.rollback()       # a read before this left a transaction open
    try:
        with connection.cursor() as cursor:
            admit(cursor)
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
