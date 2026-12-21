"""The generation of each inventory selection (ops.inventory_selection), in a transaction the caller owns. Its roles
are the Hub's and root's, not the native service's. A missing row is generation 0."""
from __future__ import annotations


def generation(tx, key: str) -> int:
    tx.cur.execute("SELECT generation FROM ops.inventory_selection WHERE selection_key = %s", (key,))
    row = tx.cur.fetchone()
    return 0 if row is None else row[0]


def lock(tx, key: str) -> None:
    """Keep other rotations of this selection out until the transaction ends, whether or not its row exists."""
    tx.cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("selection." + key,))


def raise_generation(tx, key: str) -> None:
    tx.cur.execute("INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (%s, 1)"
                   " ON CONFLICT (selection_key) DO UPDATE SET generation = ops.inventory_selection.generation + 1", (key,))
