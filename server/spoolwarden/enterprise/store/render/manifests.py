"""Manifest XML parsing, backup specification, and migration discovery."""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as ET

try:
    from ..errors import RoleCheckError
except ImportError:
    class RoleCheckError(RuntimeError):  # type: ignore[no-redef]
        """Raised when the database fails a manifest or RLS gate check."""

try:
    from ..types import BackupSpec
except ImportError:
    @dataclass(frozen=True)
    class BackupSpec:  # type: ignore[no-redef]
        schemas: tuple[str, ...]
        exclude_table_data: tuple[str, ...]


_STORE_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_MANIFEST_PATH = _STORE_DIR / "manifest.xml"
MANIFEST_PATH = _DEFAULT_MANIFEST_PATH
_DEFAULT_MIGRATIONS = _STORE_DIR / "migrations"

_OP_TOKEN_RE = re.compile(r"([a-zA-Z_]+)(?:\(([^)]*)\))?")
_MIGRATION_RE = re.compile(r"^(\d+)_.*\.sql$")
_HEADER_KIND_RE = re.compile(r"^\s*--\s*kind:\s*(expand|contract)\b", re.MULTILINE)
_HEADER_RELEASE_RE = re.compile(r"^\s*--\s*release:\s*([0-9A-Za-z._-]+)", re.MULTILINE)


@dataclass(frozen=True)
class _SchemaEntry:
    name: str
    backup: str  # "data" | "schema-only" | "none"


@dataclass(frozen=True)
class _OpSpec:
    cmd: str  # "select" | "insert" | "update" | "delete" | "all"
    columns: tuple[str, ...] = ()


@dataclass(frozen=True)
class _WriteEntry:
    role: str
    access: str  # "direct" | "function" | "api"
    ops: tuple[_OpSpec, ...] = ()
    functions: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ReadEntry:
    role: str
    access: str  # "views" | "direct" | "function" | "api"
    levels: tuple[str, ...] = ()
    functions: tuple[str, ...] = ()
    view_alias: str | None = None


@dataclass(frozen=True)
class _DefinerEntry:
    role: str
    ops: tuple[_OpSpec, ...] = ()
    tasks: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PolicyEntry:
    name: str
    command: str | None = None
    roles: tuple[str, ...] = ()
    using: str | None = None
    with_check: str | None = None
    restrictive: bool = False  # Intersect this policy with the role's ordinary direct-access policies.


@dataclass(frozen=True)
class _TaskEntry:
    name: str
    ops: tuple[str, ...] = ()


@dataclass(frozen=True)
class _FunctionEntry:
    schema: str
    name: str
    grantees: tuple[str, ...]


@dataclass(frozen=True)
class _TableEntry:
    schema: str
    name: str
    template: str
    owner_column: str | None = None
    manager_scope: str | None = None
    view_name: str | None = None
    vacuum: str | None = None
    fillfactor: int | None = None
    backup: str | None = None
    partition: str | None = None
    retention_days: int | None = None
    columns: dict[str, str] = field(default_factory=dict)
    writes: tuple[_WriteEntry, ...] = ()
    reads: tuple[_ReadEntry, ...] = ()
    tasks: tuple[_TaskEntry, ...] = ()
    definers: tuple[_DefinerEntry, ...] = ()
    policies: tuple[_PolicyEntry, ...] = ()


@dataclass(frozen=True)
class _Manifest:
    schemas: dict[str, _SchemaEntry]
    tables: dict[tuple[str, str], _TableEntry]
    functions: tuple[_FunctionEntry, ...]
    optional_roles: frozenset[str] = frozenset()  # role keys a database may lack until its administrator adds them


def _split_tokens(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(tok for tok in re.split(r"[\s,]+", raw.strip()) if tok)


def _parse_ops(raw: str | None) -> tuple[_OpSpec, ...]:
    if not raw:
        return ()
    out: list[_OpSpec] = []
    for match in _OP_TOKEN_RE.finditer(raw):
        cmd = match.group(1).lower()
        cols_raw = match.group(2)
        cols = _split_tokens(cols_raw) if cols_raw else ()
        if cmd == "all":
            out.extend((
                _OpSpec("select"),
                _OpSpec("insert"),
                _OpSpec("update"),
                _OpSpec("delete"),
            ))
        elif cmd in ("select", "insert", "update", "delete"):
            out.append(_OpSpec(cmd, cols))
    return tuple(out)


def _normalize_role_key(role_name: str) -> str:
    r = role_name.strip()
    if r.startswith("sw_"):
        return r[3:]
    return r


def _load_manifest(manifest_path: Path | None = None) -> _Manifest:
    if manifest_path is not None:
        path = manifest_path
    else:
        from .. import render as _render_pkg

        pkg_path = getattr(_render_pkg, "MANIFEST_PATH", None)
        path = pkg_path if pkg_path is not None and pkg_path != _DEFAULT_MANIFEST_PATH else MANIFEST_PATH
    tree = ET.parse(str(path))
    root = tree.getroot()
    if root is None or root.tag != "store-manifest":
        raise RoleCheckError("Invalid store manifest root element")

    schemas: dict[str, _SchemaEntry] = {}
    tables: dict[tuple[str, str], _TableEntry] = {}
    functions: list[_FunctionEntry] = []
    optional_roles: set[str] = set()

    for child in root:
        if child.tag == "role":
            if child.get("optional") == "true":
                optional_roles.add(_normalize_role_key(child.get("name") or ""))
        elif child.tag == "schema":
            name = (child.get("name") or "").strip()
            backup = (child.get("backup") or "data").strip()
            if name:
                schemas[name] = _SchemaEntry(name=name, backup=backup)
        elif child.tag == "table":
            schema = (child.get("schema") or "").strip()
            name = (child.get("name") or "").strip()
            template = (child.get("template") or "ops").strip()
            owner_col = child.get("owner-column") or child.get("owner_column")
            mgr_scope = child.get("manager-scope") or child.get("manager_scope")
            view_name = (
                child.get("view-name")
                or child.get("view_name")
                or child.get("view-alias")
                or child.get("view_alias")
            )
            vacuum = child.get("vacuum")
            ff_raw = child.get("fillfactor")
            fillfactor = int(ff_raw) if ff_raw else None
            backup = child.get("backup")
            partition = child.get("partition")
            ret_raw = child.get("retention-days") or child.get("retention_days")
            retention_days = int(ret_raw) if ret_raw else None

            cols: dict[str, str] = {}
            writes: list[_WriteEntry] = []
            reads: list[_ReadEntry] = []
            tasks: list[_TaskEntry] = []
            definers: list[_DefinerEntry] = []
            policies: list[_PolicyEntry] = []

            for sub in child:
                if sub.tag == "column":
                    cname = (sub.get("name") or "").strip()
                    ccls = (sub.get("class") or "public").strip()
                    if cname:
                        cols[cname] = ccls
                elif sub.tag == "write":
                    roles = _split_tokens(sub.get("role") or sub.get("roles"))
                    access = (sub.get("access") or "direct").strip()
                    ops = _parse_ops(sub.get("ops"))
                    funcs = _split_tokens(sub.get("functions"))
                    for r in roles:
                        writes.append(_WriteEntry(role=r, access=access, ops=ops, functions=funcs))
                elif sub.tag == "read":
                    roles = _split_tokens(sub.get("role") or sub.get("roles"))
                    access = (sub.get("access") or "direct").strip()
                    levels = _split_tokens(sub.get("levels"))
                    funcs = _split_tokens(sub.get("functions"))
                    valias = (sub.get("view-alias") or sub.get("view_alias") or "").strip() or None
                    for r in roles:
                        reads.append(
                            _ReadEntry(
                                role=r,
                                access=access,
                                levels=levels,
                                functions=funcs,
                                view_alias=valias,
                            )
                        )
                elif sub.tag == "task":
                    tname = (sub.get("name") or "").strip()
                    tops = _split_tokens(sub.get("ops"))
                    if tname:
                        tasks.append(_TaskEntry(name=tname, ops=tops))
                elif sub.tag == "definer":
                    d_roles = _split_tokens(sub.get("role") or sub.get("roles"))
                    d_ops = _parse_ops(sub.get("ops"))
                    d_tasks = _split_tokens(sub.get("tasks"))
                    for r in d_roles:
                        definers.append(_DefinerEntry(role=r, ops=d_ops, tasks=d_tasks))
                elif sub.tag == "policy":
                    pname = (sub.get("name") or "").strip()
                    pcmd = (sub.get("command") or "").strip().lower() or None
                    proles = _split_tokens(sub.get("roles") or sub.get("role"))
                    pusing = sub.get("using")
                    pcheck = sub.get("with-check") or sub.get("with_check")
                    if pname and proles:
                        policies.append(
                            _PolicyEntry(
                                name=pname,
                                command=pcmd,
                                roles=proles,
                                using=pusing,
                                with_check=pcheck,
                                restrictive=sub.get("mode") == "restrictive",
                            )
                        )

            if schema and name:
                tables[(schema, name)] = _TableEntry(
                    schema=schema,
                    name=name,
                    template=template,
                    owner_column=owner_col,
                    manager_scope=mgr_scope,
                    view_name=view_name,
                    vacuum=vacuum,
                    fillfactor=fillfactor,
                    backup=backup,
                    partition=partition,
                    retention_days=retention_days,
                    columns=cols,
                    writes=tuple(writes),
                    reads=tuple(reads),
                    tasks=tuple(tasks),
                    definers=tuple(definers),
                    policies=tuple(policies),
                )
        elif child.tag == "functions":
            for sub in child:
                if sub.tag != "function":
                    continue
                raw_name = (sub.get("name") or "").strip()
                raw_schema = (sub.get("schema") or "").strip()
                if "." in raw_name and not raw_schema:
                    raw_schema, raw_name = raw_name.split(".", 1)
                grantees = _split_tokens(
                    sub.get("execute") or sub.get("grantees") or sub.get("roles")
                )
                if raw_schema and raw_name:
                    functions.append(_FunctionEntry(schema=raw_schema, name=raw_name, grantees=grantees))
        elif child.tag == "function":
            raw_name = (child.get("name") or "").strip()
            raw_schema = (child.get("schema") or "").strip()
            if "." in raw_name and not raw_schema:
                raw_schema, raw_name = raw_name.split(".", 1)
            grantees = _split_tokens(
                child.get("execute") or child.get("grantees") or child.get("roles")
            )
            if raw_schema and raw_name:
                functions.append(_FunctionEntry(schema=raw_schema, name=raw_name, grantees=grantees))

    return _Manifest(schemas=schemas, tables=tables, functions=tuple(functions),
                     optional_roles=frozenset(optional_roles))


def backup_spec() -> BackupSpec:
    """Return backup schema and excluded-table lists derived solely from manifest.xml."""
    manifest = _load_manifest()
    schemas: list[str] = []
    exclude_table_data: list[str] = []

    for schema_name, entry in manifest.schemas.items():
        if entry.backup in ("data", "schema-only"):
            schemas.append(schema_name)

    for (schema_name, table_name), tbl in manifest.tables.items():
        schema_entry = manifest.schemas.get(schema_name)
        schema_backup = schema_entry.backup if schema_entry else "none"
        if schema_backup == "none":
            continue
        effective = tbl.backup or schema_backup
        if effective in ("schema-only", "none"):
            exclude_table_data.append(f"{schema_name}.{table_name}")

    return BackupSpec(
        schemas=tuple(schemas),
        exclude_table_data=tuple(exclude_table_data),
    )


def _effective_backup(manifest: _Manifest, tbl: _TableEntry) -> str:
    if tbl.backup:
        return tbl.backup
    sc = manifest.schemas.get(tbl.schema)
    return sc.backup if sc else "none"


def _discover_migrations(migrations_dir: Path, up_to: int | None) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    if not migrations_dir.is_dir():
        return found
    for path in migrations_dir.iterdir():
        if not path.is_file():
            continue
        m = _MIGRATION_RE.match(path.name)
        if not m:
            continue
        ver = int(m.group(1))
        if up_to is not None and ver > up_to:
            continue
        found.append((ver, path))
    found.sort(key=lambda item: (item[0], item[1].name))
    return found


def _parse_migration_meta(sql_text: str) -> tuple[str, str]:
    km = _HEADER_KIND_RE.search(sql_text)
    rm = _HEADER_RELEASE_RE.search(sql_text)
    kind = km.group(1) if km else "expand"
    release = rm.group(1) if rm else "0.0.0"
    return (kind, release)


def _seed_test_context_key(cur: Any) -> None:
    cur.execute(
        "SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'ctx' AND c.relname = 'key' AND c.relkind = 'r'"
    )
    if not cur.fetchone():
        return
    raw_key = secrets.token_bytes(32)
    padded = raw_key + b"\x00" * 32
    ikey = bytes(b ^ 0x36 for b in padded)
    okey = bytes(b ^ 0x5C for b in padded)
    cur.execute(
        "INSERT INTO ctx.key (singleton, ikey, okey) VALUES (true, %s, %s) "
        "ON CONFLICT (singleton) DO NOTHING",
        (ikey, okey),
    )


def _seed_default_process_roles(cur: Any, process_keys: tuple[str, ...]) -> None:
    cur.execute(
        "SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'ops' AND c.relname = 'process_role' AND c.relkind = 'r'"
    )
    if not cur.fetchone():
        return
    cur.execute("SELECT name FROM ops.process")
    known = {str(name) for (name,) in cur.fetchall()}    # an older schema does not hold every process
    for proc in process_keys:
        if proc not in known:
            continue
        cur.execute(
            "INSERT INTO ops.process_role (process, role) VALUES (%s, %s) "
            "ON CONFLICT (process) DO NOTHING",
            (proc, f"sw_{proc}"),
        )
