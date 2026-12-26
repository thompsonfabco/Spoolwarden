"""Whether a render would change anything.

A render rewrites grants and policies of every table and so holds exclusive locks until it commits; a running Hub waits
behind them. After a full render its inputs and the catalog it left are noted in the comment of schema `ops`. While both
are still the same a render has nothing to write; a right or a column changed by hand changes the catalog, and the next
run renders again. The note never decides what is checked: the gate runs either way."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_RENDER_DIR = Path(__file__).resolve().parent  # the render's code and, one folder up, its manifest
_SCHEMA = "ops"                                # the schema whose comment holds the note
_PREFIX = "sw-render:"                         # what the note starts with

_USER_SCHEMAS = "n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'"  # the schemas a render can touch
_CATALOG = (    # each query gives, in a fixed order, everything of one kind that a render sets
    "SELECT n.nspname, pg_get_userbyid(n.nspowner), n.nspacl::text FROM pg_namespace n WHERE " + _USER_SCHEMAS
    + " ORDER BY 1",
    "SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner), c.relacl::text, c.relrowsecurity, "
    "c.relforcerowsecurity, c.reloptions::text, CASE WHEN c.relkind = 'v' THEN pg_get_viewdef(c.oid) END "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p','v','m','S') AND "
    + _USER_SCHEMAS + " ORDER BY 1, 2",
    "SELECT n.nspname, c.relname, a.attname, a.attacl::text FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE a.attnum > 0 AND NOT a.attisdropped "   # views follow columns
    "AND c.relkind IN ('r','p','v','m') AND " + _USER_SCHEMAS + " ORDER BY 1, 2, 3",
    "SELECT schemaname, tablename, policyname, permissive, roles::text, cmd, qual, with_check FROM pg_policies "
    "ORDER BY 1, 2, 3",
    "SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), pg_get_userbyid(p.proowner), "
    "p.proacl::text, p.prosecdef, p.proconfig::text, "
    "sha256(convert_to(p.prosrc, 'UTF8')) FROM pg_proc p "    # not md5(): a server in FIPS mode refuses it
    "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE " + _USER_SCHEMAS + " ORDER BY 1, 2, 3",
    "SELECT pg_get_userbyid(defaclrole), defaclnamespace::regnamespace::text, defaclobjtype, defaclacl::text "
    "FROM pg_default_acl ORDER BY 1, 2, 3",
    "SELECT rolname FROM pg_roles ORDER BY 1",      # a role made later gets its grants only from a render
    "SELECT pg_get_userbyid(roleid), pg_get_userbyid(member) FROM pg_auth_members ORDER BY 1, 2",
)


def _plain(value: Any) -> Any:
    """The manifest as lists in an order that is the same in every process."""
    if dataclasses.is_dataclass(value):
        return [(f.name, _plain(getattr(value, f.name))) for f in dataclasses.fields(value)]
    if isinstance(value, dict):
        return sorted((repr(key), _plain(item)) for key, item in value.items())
    if isinstance(value, (set, frozenset)):
        return sorted(map(repr, value))
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _inputs(roles: dict[str, str]) -> str:
    """The digest of what a render reads: its code, the manifest, the configured roles and the month (partitions)."""
    from . import _load_manifest

    digest = hashlib.sha256(repr(_plain(_load_manifest())).encode("utf-8"))
    for path in sorted(_RENDER_DIR.glob("*.py")):
        digest.update(path.read_bytes())
    digest.update(json.dumps(roles, sort_keys=True).encode("utf-8"))
    digest.update(datetime.now(timezone.utc).strftime("%Y-%m").encode("ascii"))
    return digest.hexdigest()


def _catalog(cur: Any) -> str:
    digest = hashlib.sha256()
    for query in _CATALOG:
        cur.execute(query.replace("%", "%%"), ())
        digest.update(repr(cur.fetchall()).encode("utf-8"))
    return digest.hexdigest()


def _now(cur: Any, roles: dict[str, str]) -> str:
    return f"{_PREFIX}{_inputs(roles)}:{_catalog(cur)}"


def unchanged(cur: Any, roles: dict[str, str]) -> bool:
    """True when the last render's inputs and the catalog it left are still what they are now."""
    cur.execute("SELECT obj_description(to_regnamespace(%s), 'pg_namespace')", (_SCHEMA,))
    row = cur.fetchone()
    return bool(row and row[0]) and row[0] == _now(cur, roles)


def note(cur: Any, roles: dict[str, str]) -> None:
    """Note the render that just ran, in its transaction."""
    from psycopg import sql

    cur.execute(sql.SQL("COMMENT ON SCHEMA {} IS {}").format(sql.Identifier(_SCHEMA), sql.Literal(_now(cur, roles))))
