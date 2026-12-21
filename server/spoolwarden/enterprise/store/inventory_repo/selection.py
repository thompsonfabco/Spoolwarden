"""The generation of each inventory selection (ops.inventory_selection), in a transaction the caller owns. Its roles
are the Hub's and root's, not the native service's. A missing row is generation 0."""
from __future__ import annotations

from .. import named_lock


def generation(tx, key: str) -> int:
    tx.cur.execute("SELECT generation FROM ops.inventory_selection WHERE selection_key = %s", (key,))
    row = tx.cur.fetchone()
    return 0 if row is None else row[0]


def imported(tx, key: str) -> str | None:
    """The identity an import brought for `key`, while the generation it was imported into stands."""
    tx.cur.execute("SELECT imported_identity FROM ops.inventory_selection"
                   " WHERE selection_key = %s AND imported_generation = generation", (key,))
    row = tx.cur.fetchone()
    return None if row is None else row[0]


def keep_imported(tx, key: str, identity: str) -> None:
    """The import's write: the old identity of `key`, bound to the generation the row has now."""
    tx.cur.execute("INSERT INTO ops.inventory_selection (selection_key, imported_identity, imported_generation)"
                   " VALUES (%s, %s, 0) ON CONFLICT (selection_key) DO UPDATE SET"
                   " imported_identity = excluded.imported_identity,"
                   " imported_generation = ops.inventory_selection.generation", (key, identity))


def lock(tx, key: str) -> None:
    """Keep other rotations out until the transaction ends, whether or not the row of `key` exists (one lock for all
    selections)."""
    named_lock.take(tx.cur, named_lock.HUB, "selection")


def raise_generation(tx, key: str) -> None:
    tx.cur.execute("INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (%s, 1)"
                   " ON CONFLICT (selection_key) DO UPDATE SET generation = ops.inventory_selection.generation + 1", (key,))
