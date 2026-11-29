"""PostgreSQL repository for policy.role and policy.role_grant."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..types import RoleRecord
from . import _pg_sql, _resolve_read_rel

if TYPE_CHECKING:
    from ..tx import Tx


def _load_grants(tx: Tx, *, role_id: str | None = None) -> dict[str, tuple[dict[str, int], dict[str, int]]]:
    sql = _pg_sql()
    g_rel = _resolve_read_rel(tx, "policy", "role_grant", levels=("admin", "self"))
    if g_rel is None:
        return {}
    g_schema, g_table, _ = g_rel
    parts: list[Any] = [
        sql.SQL("SELECT role_id, scope, name, level FROM "),
        sql.Identifier(g_schema, g_table),
    ]
    params: list[Any] = []
    if role_id is not None:
        parts.append(sql.SQL(" WHERE role_id = %s"))
        params.append(role_id)
    parts.append(sql.SQL(" ORDER BY role_id ASC, scope ASC, name ASC"))
    tx.cur.execute(sql.Composed(parts), tuple(params))

    out: dict[str, tuple[dict[str, int], dict[str, int]]] = {}
    for rid, scope, name, level in tx.cur.fetchall():
        sections, functions = out.setdefault(str(rid), ({}, {}))
        if scope == "section":
            sections[str(name)] = int(level)
        elif scope == "function":
            functions[str(name)] = int(level)
    return out


def _row_to_role(
    row: tuple[Any, ...],
    grants: dict[str, tuple[dict[str, int], dict[str, int]]],
) -> RoleRecord:
    rid = str(row[0])
    sections, functions = grants.get(rid, ({}, {}))
    return RoleRecord(
        id=rid,
        name=str(row[1]),
        builtin=bool(row[2]),
        device=bool(row[3]),
        admin_class=bool(row[4]),
        sections=dict(sections),
        functions=dict(functions),
        created_at=row[5],
        updated_at=row[6],
    )


def list_roles(tx: Tx) -> list[RoleRecord]:
    """List all roles with their section and function grants. Consistency: R(lagging) / HR."""
    sql = _pg_sql()
    r_rel = _resolve_read_rel(tx, "policy", "role", levels=("admin", "self"))
    if r_rel is None:
        return []
    r_schema, r_table, _ = r_rel
    query = sql.Composed([
        sql.SQL("SELECT id, name, builtin, device, admin_class, created_at, updated_at FROM "),
        sql.Identifier(r_schema, r_table),
        sql.SQL(" ORDER BY builtin DESC, id ASC"),
    ])
    tx.cur.execute(query)
    rows = tx.cur.fetchall()
    grants = _load_grants(tx)
    return [_row_to_role(r, grants) for r in rows]


def get_role(tx: Tx, role_id: str) -> RoleRecord | None:
    """Fetch a single role and its grants by id. Consistency: R(fresh) / HR."""
    sql = _pg_sql()
    r_rel = _resolve_read_rel(tx, "policy", "role", levels=("admin", "self"))
    if r_rel is None:
        return None
    r_schema, r_table, _ = r_rel
    query = sql.Composed([
        sql.SQL("SELECT id, name, builtin, device, admin_class, created_at, updated_at FROM "),
        sql.Identifier(r_schema, r_table),
        sql.SQL(" WHERE id = %s"),
    ])
    tx.cur.execute(query, (role_id,))
    row = tx.cur.fetchone()
    if row is None:
        return None
    grants = _load_grants(tx, role_id=role_id)
    return _row_to_role(row, grants)


def create_role(
    tx: Tx,
    *,
    role_id: str,
    name: str,
    sections: dict[str, int],
    functions: dict[str, int],
) -> RoleRecord:
    """Create a custom role (admin_class is always derived by DB trigger). Handle: HW."""
    tx.cur.execute(
        "INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, false)",
        (role_id, name),
    )
    for sec_name, level in sorted(sections.items()):
        tx.cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) "
            "VALUES (%s, 'section', %s, %s)",
            (role_id, sec_name, int(level)),
        )
    for fn_name, level in sorted(functions.items()):
        tx.cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) "
            "VALUES (%s, 'function', %s, %s)",
            (role_id, fn_name, int(level)),
        )
    tx.cur.execute(
        "SELECT id, name, builtin, device, admin_class, created_at, updated_at "
        "FROM policy.role WHERE id = %s",
        (role_id,),
    )
    row = tx.cur.fetchone()
    grants = _load_grants(tx, role_id=role_id)
    return _row_to_role(row, grants)


def update_role(
    tx: Tx,
    role_id: str,
    *,
    name: str | None = None,
    sections: dict[str, int] | None = None,
    functions: dict[str, int] | None = None,
) -> RoleRecord:
    """Update a role's display name and/or grants (admin_class re-derived by trigger). Handle: HW."""
    tx.cur.execute("SELECT id FROM policy.role WHERE id = %s FOR UPDATE", (role_id,))
    if tx.cur.fetchone() is None:
        raise KeyError(role_id)

    if name is not None:
        tx.cur.execute(
            "UPDATE policy.role SET name = %s, updated_at = now() WHERE id = %s",
            (name, role_id),
        )
    else:
        tx.cur.execute(
            "UPDATE policy.role SET updated_at = now() WHERE id = %s",
            (role_id,),
        )

    if sections is not None:
        tx.cur.execute(
            "DELETE FROM policy.role_grant WHERE role_id = %s AND scope = 'section'",
            (role_id,),
        )
        for sec_name, level in sorted(sections.items()):
            tx.cur.execute(
                "INSERT INTO policy.role_grant (role_id, scope, name, level) "
                "VALUES (%s, 'section', %s, %s)",
                (role_id, sec_name, int(level)),
            )

    if functions is not None:
        tx.cur.execute(
            "DELETE FROM policy.role_grant WHERE role_id = %s AND scope = 'function'",
            (role_id,),
        )
        for fn_name, level in sorted(functions.items()):
            tx.cur.execute(
                "INSERT INTO policy.role_grant (role_id, scope, name, level) "
                "VALUES (%s, 'function', %s, %s)",
                (role_id, fn_name, int(level)),
            )

    tx.cur.execute(
        "SELECT id, name, builtin, device, admin_class, created_at, updated_at "
        "FROM policy.role WHERE id = %s",
        (role_id,),
    )
    row = tx.cur.fetchone()
    grants = _load_grants(tx, role_id=role_id)
    return _row_to_role(row, grants)


def delete_role(tx: Tx, role_id: str) -> bool:
    """Delete a custom role by id. Handle: HW."""
    tx.cur.execute("DELETE FROM policy.role WHERE id = %s", (role_id,))
    return tx.cur.rowcount > 0
