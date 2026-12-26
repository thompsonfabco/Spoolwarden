"""Transactional PostgreSQL schema migration runner, compatibility checks, and expand/contract linter.

Implements storage specification sections 9.1-9.4 and 3.5:
- forward-only numbered migrations `NNNN_name.sql` applied in a single transaction as `sw_owner`;
- exclusive lock on `ops.schema_state` and SHA-256 tamper verification of every applied migration;
- pre-migrate data-only dump via `restore.dump_to_file` when pending migrations exist on an existing schema;
- per-definer `ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC` and temporary schema `CREATE`
  grants revoked before commit;
- `ctx.key` initialization when absent and `ops.process_role` synchronization;
- manifest rendering (`render.apply_manifest`) and end-of-migrate RLS gate (`render.check_rls_gate`);
- additive non-revoking behaviour when an older release runs over a newer compatible schema (§9.2).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as DET

from ... import __version__, config
from .errors import RoleCheckError, SchemaIncompatibleError, StoreError

STORE_DIR = Path(__file__).resolve().parent
MIGRATIONS_DIR = STORE_DIR / "migrations"
SCHEMA_XML = STORE_DIR / "schema.xml"
DATASTORE_CAPABILITY = "1"    # the version of schema.xml's datastore declaration this release reads

DEFAULT_ROLES: dict[str, str] = {    # role key -> role name where database.xml names none
    "owner": "sw_owner",
    "views": "sw_views",
    "ctx": "sw_ctx",
    "mint": "sw_mint",
    "api": "sw_api",
    "service_r": "sw_service_r",
    "service_w": "sw_service_w",
    "web_r": "sw_web_r",
    "helper_r": "sw_helper_r",
    "helper_w": "sw_helper_w",
    "backup": "sw_backup",
    "inventory_r": "sw_inventory_r",
    "inventory_w": "sw_inventory_w",
}

PROCESS_ROLE_KEYS: tuple[str, ...] = (    # the ops.process names of this release
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
    "inventory_r",
    "inventory_w",
)

DEFINER_ROLE_KEYS: tuple[str, ...] = ("views", "ctx", "mint", "api")

# Target schemas where definer roles create functions/views during migrations (§9.1).
_DEFINER_SCHEMAS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ctx", ("ctx",)),
    ("auth", ("ctx", "mint")),
    ("api", ("api",)),
    ("audit", ("api",)),
    ("policy", ("api",)),
    ("v_self", ("views",)),
    ("v_manager", ("views",)),
    ("v_auditor", ("views",)),
    ("v_admin", ("views",)),
)

_MIGRATION_FILE_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_KIND_HEADER_RE = re.compile(r"^\s*--\s*(?:\S+\.sql\s+)?kind:\s*(expand|contract)\s*$", re.IGNORECASE)
_RELEASE_HEADER_RE = re.compile(r"^\s*--\s*release:\s*(\S+)\s*$", re.IGNORECASE)
_ROLE_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]{0,8}$")

# Lint patterns applied to comment- and body-stripped top-level DDL.
_NON_TX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CREATE INDEX CONCURRENTLY", re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", re.IGNORECASE)),
    ("DROP INDEX CONCURRENTLY", re.compile(r"\bDROP\s+INDEX\s+CONCURRENTLY\b", re.IGNORECASE)),
    ("REINDEX CONCURRENTLY", re.compile(r"\bREINDEX\b[^;]*\bCONCURRENTLY\b", re.IGNORECASE)),
    ("DETACH PARTITION CONCURRENTLY", re.compile(r"\bDETACH\s+PARTITION\b[^;]*\bCONCURRENTLY\b", re.IGNORECASE)),
    ("VACUUM", re.compile(r"(?:^|;)\s*VACUUM\b", re.IGNORECASE)),
    ("ALTER SYSTEM", re.compile(r"(?:^|;)\s*ALTER\s+SYSTEM\b", re.IGNORECASE)),
    ("CREATE DATABASE", re.compile(r"(?:^|;)\s*CREATE\s+DATABASE\b", re.IGNORECASE)),
    ("DROP DATABASE", re.compile(r"(?:^|;)\s*DROP\s+DATABASE\b", re.IGNORECASE)),
    ("transaction control", re.compile(r"(?:^|;)\s*(?:BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK)\b", re.IGNORECASE)),
)

_EXPAND_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DROP TABLE", re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)),
    ("DROP COLUMN", re.compile(r"\bDROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?[a-z_\"][^\s,;]*", re.IGNORECASE)),
    ("DROP INDEX", re.compile(r"\bDROP\s+INDEX\b", re.IGNORECASE)),
    ("DROP CONSTRAINT", re.compile(r"\bDROP\s+CONSTRAINT\b", re.IGNORECASE)),
    ("DROP FUNCTION", re.compile(r"\bDROP\s+FUNCTION\b", re.IGNORECASE)),
    ("DROP VIEW", re.compile(r"\bDROP\s+(?:MATERIALIZED\s+)?VIEW\b", re.IGNORECASE)),
    ("DROP TRIGGER", re.compile(r"\bDROP\s+TRIGGER\b", re.IGNORECASE)),
    ("DROP TYPE", re.compile(r"\bDROP\s+TYPE\b", re.IGNORECASE)),
    ("RENAME", re.compile(r"\bRENAME\s+(?:TO|COLUMN|CONSTRAINT|VALUE)\b", re.IGNORECASE)),
    ("ALTER COLUMN TYPE", re.compile(r"\bALTER\s+(?:COLUMN\s+)?\S+\s+(?:SET\s+DATA\s+)?TYPE\b", re.IGNORECASE)),
    ("SET NOT NULL", re.compile(r"\bALTER\s+(?:COLUMN\s+)?\S+\s+SET\s+NOT\s+NULL\b", re.IGNORECASE)),
)

_DROP_SCHEMA_RE = re.compile(r"\bDROP\s+SCHEMA\s+(?:IF\s+EXISTS\s+)?([a-z0-9_\"\.]+)", re.IGNORECASE)
_ALTER_TABLE_STMT_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([a-z0-9_\"\.]+)\s+([^;]+)",
    re.IGNORECASE,
)
_ADD_COL_NOT_NULL_RE = re.compile(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[a-z_\"][^\s,;]*[^,;]*\bNOT\s+NULL\b", re.IGNORECASE)
_CREATE_TABLE_RE = re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z0-9_\"\.]+)", re.IGNORECASE)
_DROP_TABLE_TARGET_RE = re.compile(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([a-z0-9_\"\.]+)", re.IGNORECASE)


@dataclass(frozen=True)
class MigrationFile:
    version: int
    name: str
    kind: str
    release: str
    sha256: bytes
    path: Path
    sql: str


def _pg_sql():
    from psycopg import sql
    return sql


def parse_schema_xml(data: bytes | str) -> tuple[int, int]:
    """Parse `<schema version="N" compatible_from="M"/>` using defusedxml; return (version, compatible_from)."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        root = DET.fromstring(raw)
    except Exception as exc:
        raise ValueError(f"invalid schema.xml: {exc}") from None
    if root.tag != "schema":
        raise ValueError(f"invalid schema.xml root element {root.tag!r}; expected 'schema'")
    ver_s = root.attrib.get("version", "")
    compat_s = root.attrib.get("compatible_from", "")
    if not _POS_INT_RE.fullmatch(ver_s) or not _POS_INT_RE.fullmatch(compat_s):
        raise ValueError(f"invalid schema.xml version={ver_s!r} compatible_from={compat_s!r}")
    version = int(ver_s)
    compatible_from = int(compat_s)
    if compatible_from > version:
        raise ValueError(f"schema.xml compatible_from ({compatible_from}) exceeds version ({version})")
    return version, compatible_from


def parse_datastore_modes(data: bytes | str) -> frozenset[str]:
    """The record modes a release's `schema.xml` declares it understands; empty when it declares none, declares them in
    another version of the field, or cannot be parsed."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        root = DET.fromstring(raw)
    except Exception:  # noqa: BLE001 - a malformed declaration declares nothing
        return frozenset()
    if root.tag != "schema" or root.attrib.get("datastore_capability") != DATASTORE_CAPABILITY:
        return frozenset()
    return frozenset(root.attrib.get("datastore_modes", "").split())


def parse_working_space_mb(data: bytes | str | None) -> int | None:
    """The room in MB (1 to 1048576) a release's `schema.xml` says its migration needs (`working_space_mb`); None when
    it declares none, or a value that cannot be used."""
    raw = data.encode("utf-8") if isinstance(data, str) else data or b""
    try:
        root = DET.fromstring(raw)
    except Exception:  # noqa: BLE001 - a malformed declaration declares nothing
        return None
    text = root.attrib.get("working_space_mb", "") if root.tag == "schema" else ""
    return int(text) if _POS_INT_RE.fullmatch(text) and int(text) <= 1048576 else None


def read_minimum_release(cursor: Any = None) -> str | None:
    """The oldest release the cutover row (`sw_meta.datastore_singleton`) allows on this dataset, or None when it names
    none. Raises when there is no database configured or it cannot be read. `cursor` reads on a connection the caller
    holds: the store refuses while the record says RECOVERY_REQUIRED."""
    def read(cur: Any) -> str | None:
        cur.execute("SELECT minimum_release FROM sw_meta.datastore_singleton")
        row = cur.fetchone()
        return str(row[0]) if row is not None and row[0] is not None else None

    if cursor is not None:
        return read(cursor)
    if not (config.paths().etc / "enterprise" / "database.xml").is_file():
        raise FileNotFoundError("database.xml is missing")

    from . import get as get_store

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    st_handle = get_store("helper" if is_root else "service")
    ctx_cm = st_handle.read.helper() if is_root else st_handle.read.task("status")
    with ctx_cm as tx:
        return read(tx.cur)


def schema_requirement() -> tuple[int, int]:
    """Return `(version, compatible_from)` from this release's bundled `schema.xml`."""
    return parse_schema_xml(SCHEMA_XML.read_bytes())


def check_compatibility(actual_version: int, actual_compatible_from: int) -> None:
    """Verify the database schema `(actual_version, actual_compatible_from)` fits this release (§9.3).

    Raises `SchemaIncompatibleError` when the database is older than required or newer and incompatible.
    """
    req_version, _req_compat = schema_requirement()
    if (
        actual_version < 1
        or actual_compatible_from < 1
        or actual_compatible_from > actual_version
    ):
        raise SchemaIncompatibleError(
            f"Enterprise database schema state is invalid (version {actual_version}, "
            f"compatible from {actual_compatible_from})"
        )
    if actual_version < req_version:
        raise SchemaIncompatibleError(
            f"Enterprise database schema ({actual_version}) is older than this Hub requires ({req_version})"
        )
    if actual_compatible_from > req_version:
        raise SchemaIncompatibleError(
            f"Enterprise database schema ({actual_version}) is newer than this Hub supports "
            f"(compatible from {actual_compatible_from})"
        )


def _parse_migration_headers(text: str, filename: str) -> tuple[str, str]:
    """Extract `(kind, release)` from the leading comment block of a migration file."""
    kind: str | None = None
    rel: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break
        mk = _KIND_HEADER_RE.match(stripped)
        if mk and kind is None:
            kind = mk.group(1).lower()
        mr = _RELEASE_HEADER_RE.match(stripped)
        if mr and rel is None:
            rel = mr.group(1)
    if kind is None:
        raise StoreError(f"migration {filename} is missing required '-- kind: expand|contract' header")
    return kind, rel or __version__


def discover_migrations(migrations_dir: Path | None = None) -> list[MigrationFile]:
    """Discover, validate, and sort all `NNNN_name.sql` migration files in ascending version order."""
    directory = migrations_dir if migrations_dir is not None else MIGRATIONS_DIR
    if not directory.is_dir():
        return []
    found: list[MigrationFile] = []
    seen_versions: set[int] = set()
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".sql":
            continue
        m = _MIGRATION_FILE_RE.fullmatch(path.name)
        if not m:
            raise StoreError(f"unexpected migration filename {path.name!r} (expected NNNN_name.sql)")
        ver = int(m.group(1))
        name = m.group(2)
        if ver < 1 or ver in seen_versions:
            raise StoreError(f"invalid or duplicate migration version {ver} in {path.name!r}")
        seen_versions.add(ver)
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        kind, rel = _parse_migration_headers(text, path.name)
        found.append(
            MigrationFile(
                version=ver,
                name=name,
                kind=kind,
                release=rel,
                sha256=hashlib.sha256(raw).digest(),
                path=path,
                sql=text,
            )
        )
    found.sort(key=lambda item: item.version)
    for expected, item in enumerate(found, start=1):
        if item.version != expected:
            raise StoreError(f"migration version gap: expected {expected:04d}, found {item.path.name}")
    return found


def _configured_roles() -> dict[str, str]:
    """Read logical->PostgreSQL role mapping from `database.xml` if present, else default `sw_*` names."""
    roles = dict(DEFAULT_ROLES)
    db_xml = config.paths().etc / "enterprise" / "database.xml"
    if not db_xml.is_file():
        return roles
    try:
        root = DET.fromstring(db_xml.read_bytes())
    except Exception:
        return roles
    roles_el = root.find("roles")
    if roles_el is None:
        return roles
    for key in DEFAULT_ROLES:
        val = roles_el.attrib.get(key)
        if val:
            if not _ROLE_IDENT_RE.fullmatch(val):
                raise StoreError(f"invalid role identifier {val!r} for {key!r} in database.xml")
            roles[key] = val
    return roles


def _substitute_custom_roles(sql_text: str, roles: dict[str, str]) -> str:
    """Replace default `sw_*` role names only when remote `database.xml` configures custom role names."""
    out = sql_text
    for key, default_name in DEFAULT_ROLES.items():
        custom = roles[key]
        if custom != default_name:
            out = re.sub(rf"\b{re.escape(default_name)}\b", custom, out)
    return out


def _generate_ctx_key_pads() -> tuple[bytes, bytes]:
    """Generate RFC 2104 HMAC-SHA256 64-byte inner and outer key pads from 32 random bytes (§5.2)."""
    key = secrets.token_bytes(32)
    padded = key + b"\x00" * 32
    ikey = bytes(b ^ 0x36 for b in padded)
    okey = bytes(b ^ 0x5C for b in padded)
    return ikey, okey


def _existing_owned_definer_schemas(cur: Any) -> set[str]:
    names = [schema for schema, _ in _DEFINER_SCHEMAS]
    cur.execute(
        "SELECT n.nspname "
        "FROM pg_catalog.pg_namespace n "
        "JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
        "WHERE n.nspname = ANY(%s) AND r.rolname = current_user",
        (names,),
    )
    return {row[0] for row in cur.fetchall()}


def _ensure_definer_default_privileges(cur: Any, roles: dict[str, str]) -> None:
    """Run `ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC` for owner and all definers (§9.1)."""
    sql = _pg_sql()
    cur.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
    for key in DEFINER_ROLE_KEYS:
        cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(roles[key])))
        cur.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
        cur.execute("RESET ROLE")


def _grant_definer_create(cur: Any, roles: dict[str, str]) -> None:
    sql = _pg_sql()
    owned = _existing_owned_definer_schemas(cur)
    for schema, definers in _DEFINER_SCHEMAS:
        if schema not in owned:
            continue
        for key in definers:
            cur.execute(
                sql.SQL("GRANT CREATE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema),
                    sql.Identifier(roles[key]),
                )
            )


def _revoke_definer_create(cur: Any, roles: dict[str, str]) -> None:
    sql = _pg_sql()
    owned = _existing_owned_definer_schemas(cur)
    for schema, definers in _DEFINER_SCHEMAS:
        if schema not in owned:
            continue
        for key in definers:
            cur.execute(
                sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                    sql.Identifier(schema),
                    sql.Identifier(roles[key]),
                )
            )


def _ensure_ctx_key(cur: Any) -> None:
    """Initialize `ctx.key` singleton row if the table exists and has no row yet."""
    cur.execute("SELECT to_regclass('ctx.key') IS NOT NULL")
    row = cur.fetchone()
    if not row or not row[0]:
        return
    cur.execute("SELECT 1 FROM ctx.key WHERE singleton = true")
    if cur.fetchone() is not None:
        return
    ikey, okey = _generate_ctx_key_pads()
    cur.execute(
        "INSERT INTO ctx.key (singleton, ikey, okey) VALUES (true, %s, %s) ON CONFLICT (singleton) DO NOTHING",
        (ikey, okey),
    )


def _sync_process_roles(cur: Any, roles: dict[str, str]) -> None:
    """Synchronize `ops.process_role` from configured roles without deleting unknown newer processes.

    An older schema (a dump restored at its own version) does not know every process yet; those are skipped."""
    cur.execute("SELECT to_regclass('ops.process_role') IS NOT NULL")
    row = cur.fetchone()
    if not row or not row[0]:
        return
    cur.execute("SELECT name FROM ops.process")
    known = {str(name) for (name,) in cur.fetchall()}
    for proc in PROCESS_ROLE_KEYS:
        if proc not in known:
            continue
        cur.execute(
            "INSERT INTO ops.process_role (process, role) VALUES (%s, %s) "
            "ON CONFLICT (process) DO UPDATE SET role = EXCLUDED.role "
            "WHERE ops.process_role.role IS DISTINCT FROM EXCLUDED.role",
            (proc, roles[proc]),
        )


def _check_rls_forced_only(cur: Any, owner_role: str) -> None:
    """Verify every non-partition table in `owner_role`-owned schemas still has forced RLS (§9.2 additive mode)."""
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
        "WHERE r.rolname = %s "
        "  AND c.relkind IN ('r', 'p') "
        "  AND NOT c.relispartition "
        "  AND (NOT c.relrowsecurity OR NOT c.relforcerowsecurity) "
        "ORDER BY n.nspname, c.relname",
        (owner_role,),
    )
    missing = cur.fetchall()
    if missing:
        names = ", ".join(f"{s}.{t}" for s, t in missing)
        raise RoleCheckError(f"tables without forced RLS: {names}")


def _take_pre_migrate_dump(from_version: int, to_version: int) -> Path:
    """Create `/var/backups/filament-kit/pre-migrate-<from>-<to>-<date>.dump` via `restore.dump_to_file` (§9.1)."""
    from . import restore

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backups_dir = config.paths().backups
    backups_dir.mkdir(parents=True, exist_ok=True)
    dump_path = backups_dir / f"pre-migrate-{from_version}-{to_version}-{stamp}.dump"
    restore.dump_to_file(dump_path)
    if os.name == "posix" and dump_path.is_file():
        try:
            os.chmod(dump_path, 0o600)
        except OSError:
            pass
    # the backups folder is what operators copy off the host: sealed with the backup password, as backups are
    return restore.seal_dump_at_rest(dump_path)


def _tx_context(conn: Any):
    if hasattr(conn, "transaction"):
        return conn.transaction()
    return nullcontext()


def run_migrations(
    conn: Any,
    *,
    to_version: int | None = None,
    render: bool = True,
    pre_dump: bool = True,
) -> int:
    """Apply pending migrations in one transaction and optionally render the manifest (§9.1-§9.2).

    Returns the resulting database schema version.
    """
    req_version, req_compat = schema_requirement()
    migrations = discover_migrations()
    if not migrations:
        raise StoreError(f"no migration files found in {MIGRATIONS_DIR}")
    max_local = migrations[-1].version
    if to_version is not None:
        if isinstance(to_version, bool) or not isinstance(to_version, int) or not (1 <= to_version <= max_local):
            raise ValueError(f"to_version must be between 1 and {max_local}, got {to_version!r}")
        target_version = to_version
    else:
        target_version = max_local

    roles = _configured_roles()
    sql = _pg_sql()

    with _tx_context(conn):
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '10s'")
            cur.execute("SET LOCAL statement_timeout = 0")
            # the dump before the migrations runs in this transaction and may take longer than the owner's idle limit
            cur.execute("SET LOCAL idle_in_transaction_session_timeout = 0")

            cur.execute("SELECT to_regclass('ops.schema_state') IS NOT NULL")
            state_exists = bool(cur.fetchone()[0])

            applied_versions: set[int] = set()
            current_version = 0
            current_compat = 0
            locked_state = False

            if state_exists:
                cur.execute("LOCK TABLE ops.schema_state IN EXCLUSIVE MODE")
                locked_state = True
                cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
                st_row = cur.fetchone()
                if st_row is not None:
                    current_version, current_compat = int(st_row[0]), int(st_row[1])
                cur.execute("SELECT version, name, kind, sha256 FROM ops.schema_migration ORDER BY version")
                by_ver = {m.version: m for m in migrations}
                for ver, name, _kind, raw_sha in cur.fetchall():
                    ver_i = int(ver)
                    applied_versions.add(ver_i)
                    local = by_ver.get(ver_i)
                    if local is not None:
                        recorded = bytes(raw_sha)
                        if not hmac.compare_digest(recorded, local.sha256):
                            raise StoreError(
                                f"applied migration {ver_i:04d}_{name} SHA-256 mismatch: "
                                "file checksum does not match ops.schema_migration"
                            )

            # Older release running over a newer schema (§9.2): never apply, drop, revoke, or rename.
            if current_version > target_version:
                if to_version is None:
                    check_compatibility(current_version, current_compat)
                elif current_compat > target_version:
                    raise SchemaIncompatibleError(
                        f"Enterprise database schema ({current_version}) is incompatible with target "
                        f"version {target_version} (compatible from {current_compat})"
                    )
                _ensure_ctx_key(cur)
                _sync_process_roles(cur, roles)
                if render:
                    from . import render as render_mod

                    render_mod.apply_manifest(conn, additive=True)
                    _check_rls_forced_only(cur, roles["owner"])
                return current_version

            pending = [m for m in migrations if m.version <= target_version and m.version not in applied_versions]

            # Pre-migrate data-only dump when pending migrations exist on an already-initialized schema (§9.1 step 3).
            if pending and pre_dump and current_version > 0:
                _take_pre_migrate_dump(current_version, target_version)

            if pending:
                _ensure_definer_default_privileges(cur, roles)
                for mig in pending:
                    _grant_definer_create(cur, roles)
                    body = _substitute_custom_roles(mig.sql, roles)
                    cur.execute(sql.SQL(body))
                    cur.execute("RESET ROLE")
                    if not locked_state:
                        cur.execute("SELECT to_regclass('ops.schema_state') IS NOT NULL")
                        if cur.fetchone()[0]:
                            cur.execute("LOCK TABLE ops.schema_state IN EXCLUSIVE MODE")
                            locked_state = True
                    cur.execute(
                        "INSERT INTO ops.schema_migration (version, name, kind, sha256, release) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (mig.version, mig.name, mig.kind, mig.sha256, mig.release),
                    )
                _revoke_definer_create(cur, roles)

            _ensure_ctx_key(cur)
            _sync_process_roles(cur, roles)

            if pending:
                new_version = max(current_version, pending[-1].version)
                new_compat = current_compat if current_version > 0 else min(req_compat, new_version)
                for mig in pending:
                    if mig.kind == "contract":
                        new_compat = max(new_compat, mig.version)
                if new_version == req_version:
                    new_compat = max(new_compat, req_compat)
                new_compat = max(1, min(new_compat, new_version))
                cur.execute(
                    "INSERT INTO ops.schema_state (singleton, version, compatible_from, updated_at) "
                    "VALUES (true, %s, %s, now()) "
                    "ON CONFLICT (singleton) DO UPDATE "
                    "SET version = EXCLUDED.version, compatible_from = EXCLUDED.compatible_from, updated_at = now()",
                    (new_version, new_compat),
                )
            else:
                new_version = current_version

            if render:
                from . import render as render_mod
                from .render import fingerprint

                unchanged = not pending and fingerprint.unchanged(cur, roles)
                if unchanged:   # nothing to write again; the gate still runs, and takes no lock that stops a plain read
                    render_mod.refresh_rows(conn)
                    try:
                        render_mod.check_rls_gate(conn, policy_text_noted=True)
                    except RoleCheckError:
                        unchanged = False       # mended by a full render where it can be, else refused by its gate
                if not unchanged:
                    render_mod.apply_manifest(conn, additive=False)
                    render_mod.check_rls_gate(conn)
                    fingerprint.note(cur, roles)

            return new_version


def read_schema_state(conn: Any | None = None) -> tuple[int, int] | None:
    """Read `(version, compatible_from)` from `ops.schema_state`, or None if no Enterprise database is configured.

    When `conn` is omitted, checks for `database.xml` first (returning None when absent) and opens a read-only
    transaction via `enterprise.store.get(...)`.
    """
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('ops.schema_state') IS NOT NULL")
            row = cur.fetchone()
            if not row or not row[0]:
                return None
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            st = cur.fetchone()
            return (int(st[0]), int(st[1])) if st is not None else None

    db_xml = config.paths().etc / "enterprise" / "database.xml"
    if not db_xml.is_file():
        return None

    from . import get as get_store

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    st_handle = get_store("helper" if is_root else "service")
    ctx_cm = st_handle.read.helper() if is_root else st_handle.read.task("status")
    with ctx_cm as tx:
        tx.cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        row = tx.cur.fetchone()
        return (int(row[0]), int(row[1])) if row is not None else None


# ---------------------------------------------------------------- expand / contract linter (§9.1, §9.3)

def _strip_sql_non_ddl(sql_text: str) -> str:
    """Strip comments, single-quoted literals, and dollar-quoted bodies so DDL lint checks top-level SQL only."""
    out: list[str] = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        # Line comment: -- ...\n
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            nl = sql_text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            out.append("\n")
            continue
        # Block comment: /* ... */ (supports nesting as PostgreSQL does)
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_text[i] == "/" and i + 1 < n and sql_text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql_text[i] == "*" and i + 1 < n and sql_text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
            continue
        # Single-quoted string literal (handles '' escapes)
        if ch == "'":
            i += 1
            while i < n:
                if sql_text[i] == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" '' ")
            continue
        # Dollar-quoted block: $tag$ ... $tag$
        if ch == "$":
            m = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", sql_text[i:])
            if m:
                tag = m.group(0)
                end = sql_text.find(tag, i + len(tag))
                i = n if end == -1 else end + len(tag)
                out.append(" $$ ")
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _norm_obj(name: str) -> str:
    return name.replace('"', "").strip().lower()


def _touched_tables(stripped_sql: str, *, for_expand: bool) -> set[str]:
    tables: set[str] = set()
    if for_expand:
        for m in _CREATE_TABLE_RE.finditer(stripped_sql):
            tables.add(_norm_obj(m.group(1)))
        for m in _ALTER_TABLE_STMT_RE.finditer(stripped_sql):
            tables.add(_norm_obj(m.group(1)))
    else:
        for m in _DROP_TABLE_TARGET_RE.finditer(stripped_sql):
            tables.add(_norm_obj(m.group(1)))
        for m in _ALTER_TABLE_STMT_RE.finditer(stripped_sql):
            tables.add(_norm_obj(m.group(1)))
    return tables


def lint_migration_sql(sql_text: str, *, version: int, kind: str, filename: str) -> list[str]:
    """Validate one migration against §9.1 (transactional DDL) and §9.3 (expand/contract rules)."""
    errors: list[str] = []
    if kind not in ("expand", "contract"):
        errors.append(f"{filename}: invalid kind {kind!r} (must be 'expand' or 'contract')")
        return errors

    stripped = _strip_sql_non_ddl(sql_text)

    for label, pattern in _NON_TX_PATTERNS:
        if pattern.search(stripped):
            errors.append(f"{filename}: forbidden non-transactional statement ({label})")

    if kind == "expand":
        for m in _DROP_SCHEMA_RE.finditer(stripped):
            target = _norm_obj(m.group(1))
            if not (version == 1 and target == "public"):
                errors.append(f"{filename}: expand migration must not DROP SCHEMA {target}")

        for label, pattern in _EXPAND_FORBIDDEN_PATTERNS:
            if label == "DROP COLUMN":
                # Only match DROP COLUMN (or bare ALTER TABLE ... DROP <col>) clauses, not ALTER COLUMN DROP NOT NULL.
                for am in _ALTER_TABLE_STMT_RE.finditer(stripped):
                    for clause in am.group(2).split(","):
                        if re.match(
                            r"^\s*DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(?!CONSTRAINT\b|DEFAULT\b|NOT\s+NULL\b|IDENTITY\b|EXPRESSION\b)",
                            clause,
                            re.IGNORECASE,
                        ):
                            errors.append(f"{filename}: expand migration must not DROP COLUMN on {am.group(1)}")
            elif pattern.search(stripped):
                errors.append(f"{filename}: expand migration must not contain {label}")

        for am in _ALTER_TABLE_STMT_RE.finditer(stripped):
            body = am.group(2)
            for clause in body.split(","):
                if _ADD_COL_NOT_NULL_RE.search(clause) and not re.search(r"\b(?:DEFAULT|GENERATED)\b", clause, re.IGNORECASE):
                    errors.append(
                        f"{filename}: expand migration adds NOT NULL column without DEFAULT on {am.group(1)}"
                    )

    return errors


def lint_migrations(migrations: list[MigrationFile]) -> list[str]:
    """Validate a full sequence of migrations including the same-release expand+contract rule (§9.3)."""
    errors: list[str] = []
    expanded_by_release: dict[str, set[str]] = {}

    for mig in migrations:
        errors.extend(lint_migration_sql(mig.sql, version=mig.version, kind=mig.kind, filename=mig.path.name))
        stripped = _strip_sql_non_ddl(mig.sql)
        if mig.kind == "expand":
            expanded_by_release.setdefault(mig.release, set()).update(_touched_tables(stripped, for_expand=True))
        elif mig.kind == "contract":
            contracted = _touched_tables(stripped, for_expand=False)
            same_rel_expanded = expanded_by_release.get(mig.release, set())
            overlap = sorted(contracted & same_rel_expanded)
            if overlap:
                errors.append(
                    f"{mig.path.name}: contract migration in release {mig.release} contracts object(s) "
                    f"expanded in the same release: {', '.join(overlap)}"
                )

    return errors
