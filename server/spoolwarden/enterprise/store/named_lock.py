"""The named locks of the moved stores (migration 0067): no role of theirs may take advisory locks, so each lock is a
seeded row held with FOR UPDATE until the transaction ends. A transaction takes at most one; a name not seeded is an
error."""
from __future__ import annotations

HUB = "ops.hub_lock"                 # the Hub service and root
INVENTORY = "inventory.named_lock"   # the inventory service and root
WAIT = "2s"                          # how long a lock is waited for


def take(cursor, table: str, name: str) -> None:
    """Hold the lock `name` of `table` until the transaction ends."""
    from psycopg import sql

    cursor.execute("SELECT set_config('lock_timeout', %s, true)", (WAIT,))
    cursor.execute(sql.SQL("SELECT 1 FROM {} WHERE name = %s FOR UPDATE").format(sql.Identifier(*table.split("."))),
                   (name,))
    if cursor.fetchone() is None:
        raise LookupError(f"{table} has no lock named {name!r}")


def lock_tables(cursor, tables) -> None:
    """Lock each "schema.table" in SHARE ROW EXCLUSIVE mode, in the order given, until the transaction ends."""
    from psycopg import sql

    for table in tables:
        cursor.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.Identifier(*table.split("."))))
