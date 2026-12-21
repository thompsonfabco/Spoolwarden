"""The named locks of the moved stores (migration 0067): no role of theirs may take advisory locks, so each lock is a
seeded row held with FOR UPDATE until the transaction ends. A transaction takes at most one; a name not seeded is an
error."""
from __future__ import annotations

HUB = "ops.hub_lock"                 # the Hub service and root
INVENTORY = "inventory.named_lock"   # the inventory service and root
WAIT = "2s"                          # how long a lock is waited for


def take(cursor, table: str, name: str) -> None:
    """Hold the lock `name` of `table` until the transaction ends."""
    cursor.execute("SELECT set_config('lock_timeout', %s, true)", (WAIT,))
    cursor.execute(f"SELECT 1 FROM {table} WHERE name = %s FOR UPDATE", (name,))    # `table` is HUB or INVENTORY
    if cursor.fetchone() is None:
        raise LookupError(f"{table} has no lock named {name!r}")
