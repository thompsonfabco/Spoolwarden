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

    rows = tx.cur.fetchall()
    canonical = {}
    if any(scope == "function" and name.startswith("production.") for _, scope, name, _ in rows):
        relation = _resolve_read_rel(tx, "policy", "function", levels=("self",))
        if relation is not None:
            tx.cur.execute(sql.Composed([sql.SQL("SELECT name,canonical_key FROM "), sql.Identifier(relation[0], relation[1]), sql.SQL(" WHERE canonical_key IS NOT NULL")]))
            canonical = dict(tx.cur.fetchall())
    out: dict[str, tuple[dict[str, int], dict[str, int]]] = {}
    for rid, scope, name, level in rows:
        sections, functions = out.setdefault(str(rid), ({}, {}))
        if scope == "section":
            sections[str(name)] = int(level)
        elif scope == "function":
            public_name = canonical.get(name) if name.startswith("production.") else name
            if public_name is not None:
                functions[public_name] = int(level)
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


def editor_roles(tx: Tx) -> list[RoleRecord]:
    """Read the helper editor rows and their grants in one PostgreSQL snapshot."""
    tx.cur.execute(
        "SELECT r.id, r.name, r.builtin, r.device, r.admin_class, r.created_at, r.updated_at, "
        "g.scope, CASE WHEN g.scope = 'function' AND g.name LIKE 'production.%' "
        "THEN f.canonical_key ELSE g.name END, g.level "
        "FROM policy.role r LEFT JOIN policy.role_grant g ON g.role_id = r.id "
        "LEFT JOIN policy.function f ON g.scope = 'function' AND f.name = g.name "
        "ORDER BY r.builtin DESC, r.id, g.scope, g.name"
    )
    rows = {}
    grants = {}
    for row in tx.cur.fetchall():
        rid = row[0]
        rows[rid] = row[:7]
        scope, name, level = row[7:]
        if scope is not None and name is not None:
            sections, functions = grants.setdefault(rid, ({}, {}))
            (sections if scope == "section" else functions)[name] = int(level)
    return [_row_to_role(row, grants) for row in rows.values()]


def lock_role(tx: Tx, role_id: str) -> bool:
    """Serialize grant replacement before reading the role's current grants."""
    tx.cur.execute("SELECT id FROM policy.role WHERE id = %s FOR UPDATE", (role_id,))
    return tx.cur.fetchone() is not None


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


def _write_function_grants(tx: Tx, role_id: str, functions: dict[str, int]) -> None:
    for name, level in sorted(functions.items()):
        if name.startswith("production."):
            tx.cur.execute("SELECT name FROM policy.function WHERE canonical_key=%s", (name,))
            row = tx.cur.fetchone()
            if row is None:
                raise ValueError("unknown production permission")
            name = row[0]
        tx.cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) "
            "VALUES (%s, 'function', %s, %s)", (role_id, name, int(level)),
        )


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
    _write_function_grants(tx, role_id, functions)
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
    if not lock_role(tx, role_id):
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
        _write_function_grants(tx, role_id, functions)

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
