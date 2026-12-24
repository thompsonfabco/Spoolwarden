"""The role matrix against the database: the table and column rights the manifest renders and the ones that exist."""
from __future__ import annotations

import re
from typing import Any

from .manifests import RoleCheckError, _Manifest, _load_manifest
from .rls_policies import _PolicyRecorder, _render_table_grants_and_rls
from .roles import (
    _DEFINER_KEYS,
    _PROCESS_KEYS,
    _existing_base_tables,
    _present_roles,
    _resolve_roles,
    _table_columns,
)

_IDENT = r'"(?:[^"]|"")+"'    # one quoted identifier, as sql.Identifier writes it
_PRIV = rf"(?:SELECT|INSERT|UPDATE|DELETE)(?: \({_IDENT}(?:, {_IDENT})*\))?"    # one privilege, its columns if any
# a rendered table GRANT: privileges, schema, table, roles
_GRANT_RE = re.compile(rf"^GRANT ({_PRIV}(?:, {_PRIV})*) ON TABLE ({_IDENT})\.({_IDENT}) TO ({_IDENT}(?:, {_IDENT})*)$")

# (schema, table, column or "" for the whole table, role, privilege)
_Right = tuple[str, str, str, str, str]


def _unquote(identifier: str) -> str:
    return identifier[1:-1].replace('""', '"')


def _granted(statement: str) -> list[_Right]:
    """The rights one rendered GRANT ... ON TABLE statement gives. A GRANT it cannot read is an error, never skipped."""
    m = _GRANT_RE.match(statement)
    if m is None:
        raise RoleCheckError(f"role matrix: cannot read the rendered statement {statement!r}")
    schema, table = _unquote(m.group(2)), _unquote(m.group(3))
    rights: list[_Right] = []
    for priv in re.finditer(_PRIV, m.group(1)):
        name, _, columns = priv.group(0).partition(" ")
        for column in [_unquote(c) for c in re.findall(_IDENT, columns)] or [""]:
            rights.extend((schema, table, column, _unquote(r), name) for r in re.findall(_IDENT, m.group(4)))
    return rights


def _expected_rights(
    cur: Any, sql: Any, manifest: _Manifest, base_tables: set[tuple[str, str]], roles: dict[str, str],
    rendered: dict[tuple[str, str], list[str]] | None = None,
) -> set[_Right]:
    """The rights apply_manifest (non-additive) grants on the manifest's tables; their partitions are check 2's.
    `rendered` holds the GRANTs of tables the caller has already rendered."""
    expected: set[_Right] = set()
    for key, tbl in manifest.tables.items():
        if key not in base_tables:
            continue
        grants = (rendered or {}).get(key)  # the table's GRANT statements
        if grants is None:
            rec = _PolicyRecorder(cur)
            _render_table_grants_and_rls(
                rec, sql, manifest, tbl, _table_columns(cur, key[0], key[1]), roles, {}, additive=False,
            )
            grants = rec.grants
        for statement in grants:
            if " ON SEQUENCE " not in statement:
                expected.update(right for right in _granted(statement) if right[:2] == key)
    return expected


def _actual_rights(cur: Any) -> list[tuple[str, str, str, str, str, bool]]:
    """Every table and column right in the database: a _Right, then whether its holder may grant it on."""
    cur.execute(
        "SELECT n.nspname::text, c.relname::text, ''::text, COALESCE(r.rolname::text, 'PUBLIC'), "
        "       a.privilege_type::text, a.is_grantable "
        "  FROM pg_catalog.pg_class c "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        " CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a "
        "  LEFT JOIN pg_catalog.pg_roles r ON r.oid = a.grantee "
        " WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition "
        "UNION ALL "
        "SELECT n.nspname::text, c.relname::text, t.attname::text, COALESCE(r.rolname::text, 'PUBLIC'), "
        "       a.privilege_type::text, a.is_grantable "
        "  FROM pg_catalog.pg_attribute t "
        "  JOIN pg_catalog.pg_class c ON c.oid = t.attrelid "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        " CROSS JOIN LATERAL pg_catalog.aclexplode(t.attacl) a "
        "  LEFT JOIN pg_catalog.pg_roles r ON r.oid = a.grantee "
        " WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND NOT t.attisdropped "
        " ORDER BY 1, 2, 3, 4, 5"
    )
    return [tuple(row) for row in cur.fetchall()]


def _describe(right: _Right) -> str:
    schema, table, column, role, privilege = right
    return f"{role} {privilege}{f' ({column})' if column else ''} on {schema}.{table}"


def privilege_mismatches(conn: Any, *, rendered: dict[tuple[str, str], list[str]] | None = None) -> list[str]:
    """Where the database differs from the manifest's role matrix; an empty list when it does not. Read-only, and to be
    run as the owner. It compares, on every manifest table, the table and column rights of the product's roles and
    PUBLIC (in both directions), the table's owner, and that no role but the owner is superuser or skips RLS. A role the
    product does not know (a DBA's own) is not judged."""
    from psycopg import sql

    manifest = _load_manifest()
    found: list[str] = []
    with conn.cursor() as cur:
        roles = _resolve_roles(cur, manifest)
        owner = roles["owner"]
        managed = [r for r in _present_roles((*_DEFINER_KEYS, *_PROCESS_KEYS), roles) if r != owner]
        base_tables = _existing_base_tables(cur)
        tables = base_tables.keys() & set(manifest.tables)
        judged = {*managed, "PUBLIC"}
        expected = {r for r in _expected_rights(cur, sql, manifest, base_tables, roles, rendered) if r[3] in judged}
        actual: set[_Right] = set()
        for schema, table, column, role, privilege, grantable in _actual_rights(cur):
            if (schema, table) not in tables or role not in judged:
                continue
            right = (schema, table, column, role, privilege)
            actual.add(right)
            if grantable:
                found.append(f"grant option: {_describe(right)}")
        found.extend(f"extra right: {_describe(right)}" for right in sorted(actual - expected))
        found.extend(f"missing right: {_describe(right)}" for right in sorted(expected - actual))

        cur.execute(
            "SELECT schemaname::text, tablename::text, tableowner::text FROM pg_catalog.pg_tables "
            " WHERE tableowner <> %s ORDER BY 1, 2",
            (owner,),
        )
        found.extend(
            f"table {schema}.{table} is owned by {holder}, not {owner}"
            for schema, table, holder in cur.fetchall() if (schema, table) in tables
        )
        cur.execute(
            "SELECT rolname::text FROM pg_catalog.pg_roles "
            " WHERE rolname = ANY(%s) AND (rolsuper OR rolbypassrls) ORDER BY 1",
            (managed,),
        )
        found.extend(f"role {row[0]} is superuser or bypasses RLS" for row in cur.fetchall())
    return found
