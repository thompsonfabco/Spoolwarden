"""Production scope policy repository operations for owner-level administration."""
from __future__ import annotations

from typing import Any

from . import _pg_sql


def current(cur: Any) -> dict[str, Any]:
    """Return the current production scope deployment mode and revision."""
    cur.execute("SELECT enabled,revision FROM production.scope_deployment WHERE singleton")
    record = cur.fetchone()
    if record is None:
        return {"mode": "owner_boundary", "revision": 0}
    return {"mode": "scoped" if record[0] else "locked", "revision": record[1]}


def replace(
    cur: Any,
    expected: int,
    enabled: bool,
    rows: dict[str, list[tuple[str, ...]]],
    inventories: dict[str, tuple[str, tuple[str, ...], int]],
) -> dict[str, Any]:
    """Atomically replace the production scope policy tables if the expected revision matches."""
    sql = _pg_sql()
    cur.execute("LOCK TABLE production.scope_deployment IN EXCLUSIVE MODE")
    if current(cur)["revision"] != expected:
        raise ValueError("scope policy changed; read the current revision before replacing it")
    users = sorted({row[0] for row in rows["memberships"]} | {row[0] for row in rows["projects"]})
    cur.execute("SELECT id FROM identity.app_user WHERE active AND id=ANY(%s::text[]) FOR SHARE", (users,))
    if {row[0] for row in cur.fetchall()} != set(users):
        raise ValueError("each project owner and member needs an active account record")
    for table, _, _ in reversed(inventories.values()):
        statement = sql.SQL("DELETE FROM production.{}").format(sql.Identifier(table))
        cur.execute(statement)
    for name, (table, columns, _) in inventories.items():
        statement = sql.SQL("INSERT INTO production.{} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(",").join(map(sql.Identifier, columns)),
            sql.SQL(",").join(sql.Placeholder() for _ in columns),
        )
        if rows[name]:
            cur.executemany(statement, rows[name])
    cur.execute(
        "INSERT INTO production.scope_deployment (enabled) VALUES (%s) ON CONFLICT (singleton) "
        "DO UPDATE SET enabled=excluded.enabled,revision=production.scope_deployment.revision+1",
        (enabled,),
    )
    return current(cur)
