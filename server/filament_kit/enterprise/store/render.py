"""Manifest-driven PostgreSQL privilege, RLS, view, partition, and vacuum renderer.

All dynamic SQL is constructed exclusively with ``psycopg.sql`` (``SQL``,
``Identifier``, ``Literal``, ``Composed``). No formatted SQL strings are used.
Every ``GRANT``/``REVOKE`` on a definer-owned function or view runs under
``SET ROLE <owner>`` before ``RESET ROLE`` (``sw_owner`` has ``INHERIT FALSE``).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as ET

try:
    from .errors import RoleCheckError
except ImportError:
    class RoleCheckError(RuntimeError):  # type: ignore[no-redef]
        """Raised when the database fails a manifest or RLS gate check."""

try:
    from .types import BackupSpec
except ImportError:
    @dataclass(frozen=True)
    class BackupSpec:  # type: ignore[no-redef]
        schemas: tuple[str, ...]
        exclude_table_data: tuple[str, ...]


_STORE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = _STORE_DIR / "manifest.xml"
_DEFAULT_MIGRATIONS = _STORE_DIR / "migrations"

_PROCESS_KEYS: tuple[str, ...] = (
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
)
_DEFINER_KEYS: tuple[str, ...] = ("owner", "views", "ctx", "mint", "api")
_LOGIN_KEYS: tuple[str, ...] = (
    "owner",
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
)
_READ_ONLY_KEYS: frozenset[str] = frozenset({"service_r", "web_r", "helper_r", "backup"})
_VIEW_SCHEMAS: dict[str, str] = {
    "self": "v_self",
    "manager": "v_manager",
    "auditor": "v_auditor",
    "admin": "v_admin",
}
# The manager scope of an owned table without a manifest manager-scope; only declared scopes (render writes them to
# policy.function.manager_scope) reach the manager tier in ctx._at_least_p.
_DEFAULT_MANAGER_SCOPE = "enterprise.users"

_INTERNAL_CTX_FUNCS: frozenset[tuple[str, str]] = frozenset({
    ("ctx", "_mac"),
    ("ctx", "_set"),
    ("ctx", "_get"),
    # the helpers that take the array ctx._get() verified (0002_ctx_rls.sql)
    ("ctx", "_has_p"),
    ("ctx", "_floor_ok_p"),
    ("ctx", "_own_account_p"),
    ("ctx", "_is_admin_p"),
    ("ctx", "_at_least_p"),
    ("ctx", "_visible_users_p"),
    ("ctx", "_may_manage_p"),
})

_CTX_READ_TABLES: frozenset[tuple[str, str]] = frozenset({
    ("ctx", "key"),
    ("auth", "session"),
    ("auth", "session_seal"),
    ("auth", "seal_credential"),
    ("auth", "code_grant"),
    ("auth", "session_revocation"),
    ("identity", "app_user"),
    ("identity", "credential"),
    ("identity", "credential_type"),
    ("identity", "service_account"),
    ("identity", "service_account_cidr"),
    ("identity", "service_account_disable"),
    ("policy", "document"),
    ("policy", "role"),
    ("policy", "role_grant"),
    ("policy", "function"),
    ("policy", "device_role"),
    ("ops", "task_grant"),
    ("ops", "process_role"),
})

_MINT_SELECT_TABLES: frozenset[tuple[str, str]] = frozenset({
    ("policy", "document"),
    ("policy", "role"),
    ("identity", "app_user"),
    ("ops", "process_role"),
})

_SELF_CHECK_TABLES: frozenset[tuple[str, str]] = frozenset({
    ("restore_state", "restore_pending"),
    ("ops", "schema_state"),
    ("ops", "schema_migration"),
    ("ops", "process"),
    ("ops", "process_role"),
    ("ops", "task"),
    ("ops", "task_grant"),
})

_API_CONFIG_READ_TABLES: frozenset[tuple[str, str]] = frozenset({
    ("ops", "process_role"),
    ("policy", "document"),
    ("policy", "source_setting"),
    ("policy", "group_rule"),
    ("policy", "device_role"),
    ("policy", "role"),
    ("policy", "role_grant"),
    ("policy", "function"),
    ("audit", "kind"),
    ("audit", "chain_start"),
})

_CHURN_FILLFACTOR: dict[tuple[str, str], int] = {
    ("audit", "chain_head"): 50,
    ("auth", "attempt"): 70,
    ("auth", "attempt_counter"): 70,
}

# Built-in function EXECUTE grant map: (schema, func_name) -> frozenset of logical role keys.
# Owner always retains implicit EXECUTE; internal ctx._mac/_set/_get are NEVER granted.
_BUILTIN_FUNCTION_GRANTS: dict[tuple[str, str], frozenset[str]] = {
    ("ops", "new_id"): frozenset({"owner", "mint", "api", "helper_w"}),
    ("audit", "values_ok"): frozenset({"owner", "api", "helper_w"}),
    ("audit", "_f"): frozenset({"owner", "api"}),
    ("audit", "payload_v2"): frozenset({"owner", "api"}),
    ("policy", "role_for_groups"): frozenset({"api"}),
    ("policy", "federated_aal"): frozenset({"api"}),
    ("auth", "second_factor_required"): frozenset({"ctx", "api", "helper_r", "helper_w"}),
    ("auth", "session_mint"): frozenset({"helper_w", "api"}),
    ("ctx", "public_policy"): frozenset({"service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "kind"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "user_id"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "role_id"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "aal"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "session_id"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "task"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "is_root_task"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "restricted"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "has"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "is_admin"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "at_least"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "visible_users"): frozenset({"views", "api", "service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "role_is_subset"): frozenset({"helper_r", "helper_w"}),
    ("ctx", "begin_user"): frozenset({"service_r", "service_w", "web_r", "helper_r", "helper_w"}),
    ("ctx", "begin_service_account"): frozenset({"service_r", "service_w"}),
    ("ctx", "begin_setup_code"): frozenset({"service_r", "service_w"}),
    ("ctx", "begin_device"): frozenset({"service_r", "service_w"}),
    ("ctx", "begin_task"): frozenset({"service_r", "service_w", "helper_r", "helper_w"}),
    ("api", "session_from_federated"): frozenset({"service_w"}),
    ("api", "pkce_put_federated"): frozenset({"service_w"}),
    ("api", "pkce_exchange"): frozenset({"service_w"}),
    ("api", "session_touch"): frozenset({"service_w"}),
    ("api", "session_revoke"): frozenset({"service_w"}),
    ("api", "session_revoke_user"): frozenset({"service_w"}),
    ("api", "session_revoke_by_sid"): frozenset({"service_w"}),
    ("api", "session_revoke_by_subject"): frozenset({"service_w"}),
    ("api", "revocation_note"): frozenset({"service_w"}),
    ("api", "revoked_at"): frozenset({"service_w"}),
    ("api", "pending_put"): frozenset({"service_w"}),
    ("api", "pending_get"): frozenset({"service_w"}),
    ("api", "pending_add_satisfied"): frozenset({"service_w"}),
    ("api", "pending_fail"): frozenset({"service_w"}),
    ("api", "pending_take"): frozenset({"service_w"}),
    ("api", "attempt_reserve"): frozenset({"service_w"}),
    ("api", "attempt_count"): frozenset({"service_w"}),
    ("api", "attempt_refund"): frozenset({"service_w"}),
    ("api", "marker_set"): frozenset({"service_w"}),
    ("api", "marker_live"): frozenset({"service_w"}),
    ("api", "marker_delete_prefix"): frozenset({"service_w"}),
    ("api", "saml_request_put"): frozenset({"service_w"}),
    ("api", "saml_request_take"): frozenset({"service_w"}),
    ("api", "saml_assertion_claim"): frozenset({"service_w"}),
    ("api", "oidc_flow_put"): frozenset({"service_w"}),
    ("api", "oidc_flow_take"): frozenset({"service_w"}),
    ("api", "oidc_jti_claim"): frozenset({"service_w"}),
    ("api", "signin_account_lookup"): frozenset({"service_w"}),
    ("api", "user_upsert_federated"): frozenset({"service_w"}),
    ("api", "user_touch_login"): frozenset({"service_w"}),
    ("api", "sa_disable"): frozenset({"service_w"}),
    ("api", "sa_use_note"): frozenset({"service_w"}),
    ("api", "config_secret_get"): frozenset({"service_w"}),
    ("api", "acme_account_get"): frozenset({"service_w"}),
    ("api", "acme_account_put"): frozenset({"service_w"}),
    ("api", "note_set"): frozenset({"service_w"}),
    ("api", "ldap_snapshot_put"): frozenset({"service_w"}),
    ("api", "ldap_snapshot_get"): frozenset({"service_w"}),
    ("api", "ldap_snapshot_clear"): frozenset({"service_w"}),
    ("api", "cleanup_expired_flows"): frozenset({"service_w", "helper_w"}),
    ("api", "kind_security"): frozenset({"service_w", "helper_w"}),
    ("api", "event_append"): frozenset({"service_w", "helper_w"}),
    ("api", "siem_target_update"): frozenset({"service_w"}),
}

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
    path = manifest_path or MANIFEST_PATH
    tree = ET.parse(str(path))
    root = tree.getroot()
    if root is None or root.tag != "store-manifest":
        raise RoleCheckError("Invalid store manifest root element")

    schemas: dict[str, _SchemaEntry] = {}
    tables: dict[tuple[str, str], _TableEntry] = {}
    functions: list[_FunctionEntry] = []

    for child in root:
        if child.tag == "schema":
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

    return _Manifest(schemas=schemas, tables=tables, functions=tuple(functions))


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


def _resolve_roles(cur: Any) -> dict[str, str]:
    """Map logical role keys (owner, service_r, ...) to PostgreSQL role names."""
    roles: dict[str, str] = {k: f"sw_{k}" for k in (*_DEFINER_KEYS, *_PROCESS_KEYS)}
    cur.execute("SELECT current_user::text")
    row = cur.fetchone()
    if row and row[0]:
        roles["owner"] = row[0]

    cur.execute(
        "SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'ops' AND c.relname = 'process_role' AND c.relkind = 'r'"
    )
    if cur.fetchone():
        cur.execute("SELECT process, role::text FROM ops.process_role")
        for proc, role_name in cur.fetchall():
            if proc in roles and role_name:
                roles[proc] = role_name
    return roles


def _existing_pg_roles(cur: Any) -> set[str]:
    cur.execute("SELECT rolname::text FROM pg_catalog.pg_roles")
    return {row[0] for row in cur.fetchall()}


def _existing_schemas(cur: Any) -> set[str]:
    cur.execute(
        "SELECT nspname::text FROM pg_catalog.pg_namespace "
        "WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema'"
    )
    return {row[0] for row in cur.fetchall()}


def _existing_base_tables(cur: Any) -> dict[tuple[str, str], dict[str, Any]]:
    cur.execute(
        "SELECT n.nspname::text, c.relname::text, c.relkind::text, "
        "       c.relrowsecurity, c.relforcerowsecurity "
        "  FROM pg_catalog.pg_class c "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        " WHERE c.relkind IN ('r', 'p') "
        "   AND NOT c.relispartition "
        "   AND n.nspname NOT LIKE 'pg_%' "
        "   AND n.nspname <> 'information_schema'"
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for nsp, rel, kind, rls, force_rls in cur.fetchall():
        out[(nsp, rel)] = {
            "relkind": kind,
            "rls": bool(rls),
            "force_rls": bool(force_rls),
        }
    return out


def _table_columns(cur: Any, schema: str, table: str) -> list[str]:
    cur.execute(
        "SELECT a.attname::text "
        "  FROM pg_catalog.pg_attribute a "
        "  JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        " WHERE n.nspname = %s AND c.relname = %s "
        "   AND a.attnum > 0 AND NOT a.attisdropped "
        " ORDER BY a.attnum",
        (schema, table),
    )
    return [row[0] for row in cur.fetchall()]


def _existing_policies(cur: Any, schema: str, table: str) -> set[str]:
    cur.execute(
        "SELECT policyname::text FROM pg_catalog.pg_policies "
        "WHERE schemaname = %s AND tablename = %s",
        (schema, table),
    )
    return {row[0] for row in cur.fetchall()}


def _set_role_default_privs(cur: Any, roles: dict[str, str], existing_roles: set[str], sql: Any) -> None:
    """Revoke PUBLIC EXECUTE on future functions for every definer role."""
    owner_role = roles["owner"]
    cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"))
    for key in ("views", "ctx", "mint", "api"):
        rname = roles[key]
        if rname == owner_role or rname not in existing_roles:
            continue
        cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(rname)))
        try:
            cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"))
        finally:
            cur.execute(sql.SQL("RESET ROLE"))


def _expand_role_token(token: str, roles: dict[str, str]) -> list[str]:
    norm = _normalize_role_key(token)
    if norm in ("all_login", "login", "*"):
        return [roles[k] for k in _LOGIN_KEYS]
    if norm in roles:
        return [roles[norm]]
    return [token]


def _effective_backup(manifest: _Manifest, tbl: _TableEntry) -> str:
    if tbl.backup:
        return tbl.backup
    sc = manifest.schemas.get(tbl.schema)
    return sc.backup if sc else "none"


def _create_policy(
    cur: Any,
    sql: Any,
    schema: str,
    table: str,
    policy_name: str,
    cmd: str | None,
    to_roles: list[str],
    using_expr: Any | None,
    check_expr: Any | None,
    *,
    existing: set[str],
    additive: bool,
) -> None:
    if not to_roles:
        return
    if policy_name in existing:
        return
    parts: list[Any] = [
        sql.SQL("CREATE POLICY {} ON {}.{}").format(
            sql.Identifier(policy_name),
            sql.Identifier(schema),
            sql.Identifier(table),
        )
    ]
    if cmd:
        cmd_map = {
            "SELECT": sql.SQL(" FOR SELECT"),
            "INSERT": sql.SQL(" FOR INSERT"),
            "UPDATE": sql.SQL(" FOR UPDATE"),
            "DELETE": sql.SQL(" FOR DELETE"),
        }
        parts.append(cmd_map[cmd])
    parts.append(
        sql.SQL(" TO {}").format(sql.SQL(", ").join(sql.Identifier(r) for r in to_roles))
    )
    if using_expr is not None:
        parts.append(sql.SQL(" USING (") + using_expr + sql.SQL(")"))
    if check_expr is not None:
        parts.append(sql.SQL(" WITH CHECK (") + check_expr + sql.SQL(")"))
    cur.execute(sql.Composed(parts))
    existing.add(policy_name)


def _owned_read_expr(sql: Any, tbl: _TableEntry, cols: list[str]) -> Any:
    scope = tbl.manager_scope or _DEFAULT_MANAGER_SCOPE
    owner_col = tbl.owner_column
    if owner_col is None:
        if "user_id" in cols:
            owner_col = "user_id"
        elif "owner_id" in cols:
            owner_col = "owner_id"
        elif "service_account_id" in cols:
            owner_col = "service_account_id"
        else:
            owner_col = "id"

    if owner_col == "service_account_id" and (tbl.schema, tbl.name) != ("identity", "service_account"):
        return sql.SQL(
            "(SELECT ctx.is_admin()) OR EXISTS ("
            "SELECT 1 FROM identity.service_account sa "
            "WHERE sa.id = service_account_id "
            "AND sa.owner_id IN (SELECT ctx.visible_users({})))"
        ).format(sql.Literal(scope))

    return sql.SQL(
        "(SELECT ctx.is_admin()) OR {} IN (SELECT ctx.visible_users({}))"
    ).format(sql.Identifier(owner_col), sql.Literal(scope))


def _task_in_expr(sql: Any, tasks: tuple[str, ...]) -> Any:
    if len(tasks) == 1:
        return sql.SQL("(SELECT ctx.task()) = {}").format(sql.Literal(tasks[0]))
    return sql.SQL("(SELECT ctx.task()) IN ({})").format(
        sql.SQL(", ").join(sql.Literal(t) for t in tasks)
    )


def _api_spec_from_manifest(tbl: _TableEntry) -> tuple[list[_OpSpec], tuple[str, ...]]:
    """Return (api_ops, task_names) for sw_api access, derived from manifest <definer> or <write access='api'>."""
    key = (tbl.schema, tbl.name)
    manifest_tasks = tuple(dict.fromkeys(t.name for t in tbl.tasks))
    api_definers = [d for d in tbl.definers if _normalize_role_key(d.role) == "api"]
    if api_definers:
        ops: list[_OpSpec] = []
        tasks_list: list[str] = []
        for d in api_definers:
            ops.extend(d.ops)
            for t in d.tasks:
                if t not in tasks_list:
                    tasks_list.append(t)
        # api.sa_use_note queries identity.service_account_use before inserting
        if key == ("identity", "service_account_use"):
            cmds = {op.cmd.upper() for op in ops}
            if "INSERT" in cmds and "SELECT" not in cmds:
                ops.insert(0, _OpSpec("select"))
        return (ops, tuple(tasks_list) or manifest_tasks)

    # Extensible feature tables declaring <write role="service_w" access="api" .../> without <definer>
    if any(w.access == "api" for w in tbl.writes):
        return (
            [_OpSpec("select"), _OpSpec("insert"), _OpSpec("update"), _OpSpec("delete")],
            manifest_tasks,
        )
    return ([], manifest_tasks)


def _grant_table_cmd(
    cur: Any,
    sql: Any,
    schema: str,
    table: str,
    role_name: str,
    op: _OpSpec,
) -> None:
    cmd_upper = op.cmd.upper()
    if cmd_upper in ("SELECT", "INSERT", "UPDATE") and op.columns:
        cmd_sql_col = {
            "SELECT": sql.SQL("SELECT"),
            "INSERT": sql.SQL("INSERT"),
            "UPDATE": sql.SQL("UPDATE"),
        }[cmd_upper]
        cur.execute(
            sql.SQL("GRANT {} ({}) ON TABLE {}.{} TO {}").format(
                cmd_sql_col,
                sql.SQL(", ").join(sql.Identifier(c) for c in op.columns),
                sql.Identifier(schema),
                sql.Identifier(table),
                sql.Identifier(role_name),
            )
        )
        return
    cmd_sql = {
        "SELECT": sql.SQL("SELECT"),
        "INSERT": sql.SQL("INSERT"),
        "UPDATE": sql.SQL("UPDATE"),
        "DELETE": sql.SQL("DELETE"),
    }[cmd_upper]
    cur.execute(
        sql.SQL("GRANT {} ON TABLE {}.{} TO {}").format(
            cmd_sql,
            sql.Identifier(schema),
            sql.Identifier(table),
            sql.Identifier(role_name),
        )
    )


def _render_table_grants_and_rls(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    tbl: _TableEntry,
    cols: list[str],
    roles: dict[str, str],
    schema_usage: dict[str, set[str]],
    *,
    additive: bool,
) -> None:
    schema, table = tbl.schema, tbl.name
    key = (schema, table)
    owner_role = roles["owner"]
    backup_role = roles["backup"]
    views_role = roles["views"]
    ctx_role = roles["ctx"]
    mint_role = roles["mint"]
    api_role = roles["api"]
    helper_r = roles["helper_r"]
    helper_w = roles["helper_w"]
    login_roles = [roles[k] for k in _LOGIN_KEYS]

    cur.execute(
        sql.SQL("ALTER TABLE {}.{} ENABLE ROW LEVEL SECURITY").format(
            sql.Identifier(schema), sql.Identifier(table)
        )
    )
    cur.execute(
        sql.SQL("ALTER TABLE {}.{} FORCE ROW LEVEL SECURITY").format(
            sql.Identifier(schema), sql.Identifier(table)
        )
    )

    if not additive:
        cur.execute(
            sql.SQL("REVOKE ALL ON TABLE {}.{} FROM PUBLIC").format(
                sql.Identifier(schema), sql.Identifier(table)
            )
        )
        non_owner_roles = [
            roles[k] for k in (*_DEFINER_KEYS, *_PROCESS_KEYS) if roles[k] != owner_role
        ]
        cur.execute(
            sql.SQL("REVOKE ALL ON TABLE {}.{} FROM {}").format(
                sql.Identifier(schema),
                sql.Identifier(table),
                sql.SQL(", ").join(sql.Identifier(r) for r in non_owner_roles),
            )
        )
        for pol in _existing_policies(cur, schema, table):
            cur.execute(
                sql.SQL("DROP POLICY {} ON {}.{}").format(
                    sql.Identifier(pol),
                    sql.Identifier(schema),
                    sql.Identifier(table),
                )
            )
        existing_pols: set[str] = set()
    else:
        existing_pols = _existing_policies(cur, schema, table)

    true_expr = sql.SQL("true")

    # 1. Owner policy
    _create_policy(
        cur, sql, schema, table, f"{table}_owner",
        None, [owner_role], true_expr, true_expr,
        existing=existing_pols, additive=additive,
    )

    # 1b. Explicit <policy> elements declared on this table in manifest.xml
    for pol in tbl.policies:
        pol_roles: list[str] = []
        for tok in pol.roles:
            for rname in _expand_role_token(tok, roles):
                if rname not in pol_roles:
                    pol_roles.append(rname)
        u_expr = (
            true_expr
            if (pol.using is not None and pol.using.strip().lower() == "true")
            else (sql.SQL(pol.using) if pol.using is not None else None)
        )
        c_expr = (
            true_expr
            if (pol.with_check is not None and pol.with_check.strip().lower() == "true")
            else (sql.SQL(pol.with_check) if pol.with_check is not None else None)
        )
        _create_policy(
            cur,
            sql,
            schema,
            table,
            pol.name,
            pol.command.upper() if pol.command else None,
            pol_roles,
            u_expr,
            c_expr,
            existing=existing_pols,
            additive=additive,
        )

    # 2. Backup SELECT grant & policy (never for backup="none" tables like ctx.key or restore_state.restore_pending)
    if _effective_backup(manifest, tbl) != "none":
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(backup_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(backup_role)
        _create_policy(
            cur, sql, schema, table, f"{table}_backup_select",
            "SELECT", [backup_role], true_expr, None,
            existing=existing_pols, additive=additive,
        )
        # pg_dump --data-only also reads the sequences the dumped tables own (identity columns); SELECT on a
        # sequence reads its value and nothing else. Only sequences owned by this table, never a whole schema.
        cur.execute(
            "SELECT sn.nspname::text, sc.relname::text "
            "  FROM pg_catalog.pg_depend d "
            "  JOIN pg_catalog.pg_class sc ON sc.oid = d.objid AND sc.relkind = 'S' "
            "  JOIN pg_catalog.pg_namespace sn ON sn.oid = sc.relnamespace "
            " WHERE d.classid = 'pg_catalog.pg_class'::regclass "
            "   AND d.refclassid = 'pg_catalog.pg_class'::regclass "
            "   AND d.refobjid = %s::regclass "
            "   AND d.deptype IN ('a', 'i')",
            (f"{schema}.{table}",),
        )
        for seq_schema, seq_name in cur.fetchall():
            cur.execute(
                sql.SQL("GRANT SELECT ON SEQUENCE {}.{} TO {}").format(
                    sql.Identifier(seq_schema), sql.Identifier(seq_name), sql.Identifier(backup_role)
                )
            )

    # 3. Self-check tables readable by all 7 login roles (incl. restore_state.restore_pending)
    if key in _SELF_CHECK_TABLES:
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema),
                sql.Identifier(table),
                sql.SQL(", ").join(sql.Identifier(r) for r in login_roles),
            )
        )
        for lr in login_roles:
            schema_usage.setdefault(schema, set()).add(lr)
        _create_policy(
            cur, sql, schema, table, f"{table}_login_select",
            "SELECT", login_roles, true_expr, None,
            existing=existing_pols, additive=additive,
        )

    # 4. sw_ctx grants & policies (from manifest <definer role="sw_ctx"> or fallback)
    ctx_definers = [d for d in tbl.definers if _normalize_role_key(d.role) == "ctx"]
    if ctx_definers:
        for d in ctx_definers:
            for op in d.ops:
                _grant_table_cmd(cur, sql, schema, table, ctx_role, op)
                cmd_u = op.cmd.upper()
                schema_usage.setdefault(schema, set()).add(ctx_role)
                if cmd_u == "SELECT":
                    _create_policy(
                        cur, sql, schema, table, f"{table}_ctx_select",
                        "SELECT", [ctx_role], true_expr, None,
                        existing=existing_pols, additive=additive,
                    )
    elif key in _CTX_READ_TABLES:
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(ctx_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(ctx_role)
        _create_policy(
            cur, sql, schema, table, f"{table}_ctx_select",
            "SELECT", [ctx_role], true_expr, None,
            existing=existing_pols, additive=additive,
        )

    # 5. sw_mint grants & policies (from manifest <definer role="sw_mint"> or fallback)
    mint_definers = [d for d in tbl.definers if _normalize_role_key(d.role) == "mint"]
    if mint_definers:
        for d in mint_definers:
            for op in d.ops:
                _grant_table_cmd(cur, sql, schema, table, mint_role, op)
                cmd_u = op.cmd.upper()
                schema_usage.setdefault(schema, set()).add(mint_role)
                if cmd_u == "INSERT":
                    _create_policy(
                        cur, sql, schema, table, f"{table}_mint_insert",
                        "INSERT", [mint_role], None, true_expr,
                        existing=existing_pols, additive=additive,
                    )
                elif cmd_u == "UPDATE":
                    _create_policy(
                        cur, sql, schema, table, f"{table}_mint_update",
                        "UPDATE", [mint_role], true_expr, true_expr,
                        existing=existing_pols, additive=additive,
                    )
                else:
                    _create_policy(
                        cur, sql, schema, table, f"{table}_mint_{cmd_u.lower()}",
                        cmd_u, [mint_role], true_expr, None,
                        existing=existing_pols, additive=additive,
                    )
    elif key == ("auth", "session"):
        cur.execute(
            sql.SQL("GRANT SELECT, INSERT, DELETE ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(mint_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(mint_role)
        _create_policy(
            cur, sql, schema, table, f"{table}_mint_select",
            "SELECT", [mint_role], true_expr, None,
            existing=existing_pols, additive=additive,
        )
        _create_policy(
            cur, sql, schema, table, f"{table}_mint_insert",
            "INSERT", [mint_role], None, true_expr,
            existing=existing_pols, additive=additive,
        )
        _create_policy(
            cur, sql, schema, table, f"{table}_mint_delete",
            "DELETE", [mint_role], true_expr, None,
            existing=existing_pols, additive=additive,
        )
    elif key in _MINT_SELECT_TABLES:
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(mint_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(mint_role)
        _create_policy(
            cur, sql, schema, table, f"{table}_mint_select",
            "SELECT", [mint_role], true_expr, None,
            existing=existing_pols, additive=additive,
        )

    # 6. Direct reads from manifest (e.g. helper_r; never ctx.key)
    if key != ("ctx", "key"):
        direct_read_roles: list[str] = []
        for rd in tbl.reads:
            if rd.access != "direct":
                continue
            for rname in _expand_role_token(rd.role, roles):
                if rname == owner_role or rname in direct_read_roles:
                    continue
                direct_read_roles.append(rname)
        for rname in direct_read_roles:
            cur.execute(
                sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(table), sql.Identifier(rname)
                )
            )
            schema_usage.setdefault(schema, set()).add(rname)
        if direct_read_roles:
            _create_policy(
                cur, sql, schema, table, f"{table}_direct_read_select",
                "SELECT", direct_read_roles, true_expr, None,
                existing=existing_pols, additive=additive,
            )

    # 7. Direct writes from manifest (e.g. helper_w; never ctx.key)
    if key != ("ctx", "key"):
        direct_writes_by_role: dict[str, list[_OpSpec]] = {}
        for wr in tbl.writes:
            if wr.access != "direct":
                continue
            ops = wr.ops or (
                _OpSpec("select"),
                _OpSpec("insert"),
                _OpSpec("update"),
                _OpSpec("delete"),
            )
            for rname in _expand_role_token(wr.role, roles):
                if rname == owner_role:
                    continue
                direct_writes_by_role.setdefault(rname, []).extend(ops)

        for rname, op_list in direct_writes_by_role.items():
            cmds_present: set[str] = set()
            for op in op_list:
                _grant_table_cmd(cur, sql, schema, table, rname, op)
                cmds_present.add(op.cmd.upper())
            # UPDATE/DELETE WHERE and RETURNING require SELECT privilege on the table
            if ("UPDATE" in cmds_present or "DELETE" in cmds_present or "INSERT" in cmds_present) and "SELECT" not in cmds_present:
                cur.execute(
                    sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                        sql.Identifier(schema), sql.Identifier(table), sql.Identifier(rname)
                    )
                )
                cmds_present.add("SELECT")
            schema_usage.setdefault(schema, set()).add(rname)

            role_tag = "helper" if rname in (helper_r, helper_w) else rname
            if "SELECT" in cmds_present:
                _create_policy(
                    cur, sql, schema, table, f"{table}_{role_tag}_select",
                    "SELECT", [rname], true_expr, None,
                    existing=existing_pols, additive=additive,
                )
            if "INSERT" in cmds_present:
                _create_policy(
                    cur, sql, schema, table, f"{table}_{role_tag}_insert",
                    "INSERT", [rname], None, true_expr,
                    existing=existing_pols, additive=additive,
                )
            if "UPDATE" in cmds_present:
                _create_policy(
                    cur, sql, schema, table, f"{table}_{role_tag}_update",
                    "UPDATE", [rname], true_expr, true_expr,
                    existing=existing_pols, additive=additive,
                )
            if "DELETE" in cmds_present:
                _create_policy(
                    cur, sql, schema, table, f"{table}_{role_tag}_delete",
                    "DELETE", [rname], true_expr, None,
                    existing=existing_pols, additive=additive,
                )

    # 8. sw_views SELECT grant & policy (for any table with view readers)
    has_views = any(rd.access == "views" and rd.levels for rd in tbl.reads)
    if has_views:
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(views_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(views_role)

        if key == ("audit", "event"):
            # F-076: non-security events to every verified context, security events at auditor level only
            views_expr = sql.SQL(
                "(NOT security AND (SELECT ctx.kind()) IS NOT NULL) "
                "OR (SELECT ctx.at_least('auditor', NULL))"
            )
        elif key in (("audit", "chain_head"), ("audit", "siem_target"), ("audit", "prune_log")):
            views_expr = sql.SQL("(SELECT ctx.at_least('auditor', NULL))")
        elif key == ("audit", "condition"):
            views_expr = sql.SQL(
                "((NOT EXISTS (SELECT 1 FROM audit.kind k WHERE k.name = event_kind AND k.security)) "
                "AND (SELECT ctx.kind()) IS NOT NULL) "
                "OR (SELECT ctx.at_least('auditor', NULL))"
            )
        elif key == ("ops", "note"):
            views_expr = sql.SQL("(SELECT ctx.is_admin()) OR (SELECT ctx.task()) = 'status'")
        elif key == ("ops", "acme_account"):
            views_expr = sql.SQL("(SELECT ctx.is_admin())")
        elif tbl.template == "owned":
            views_expr = _owned_read_expr(sql, tbl, cols)
        elif tbl.template in ("config", "ops", "audit"):
            views_expr = sql.SQL("(SELECT ctx.kind()) IS NOT NULL")
        else:
            views_expr = sql.SQL("(SELECT ctx.is_admin())")

        _create_policy(
            cur, sql, schema, table, f"{table}_views_select",
            "SELECT", [views_role], views_expr, None,
            existing=existing_pols, additive=additive,
        )

    # 9. sw_api grants & separate single-command policies
    api_ops, api_tasks = _api_spec_from_manifest(tbl)
    api_cmds = {op.cmd.upper() for op in api_ops}
    if api_ops:
        for op in api_ops:
            _grant_table_cmd(cur, sql, schema, table, api_role, op)
        schema_usage.setdefault(schema, set()).add(api_role)

        if key == ("audit", "event"):
            # Strictly INSERT only; ZERO SELECT on audit.event
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, true_expr,
                existing=existing_pols, additive=additive,
            )
        elif key in (("audit", "chain_head"), ("audit", "spool_seen"), ("audit", "condition")) or key in _API_CONFIG_READ_TABLES:
            if "SELECT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_select",
                    "SELECT", [api_role], true_expr, None,
                    existing=existing_pols, additive=additive,
                )
            if "INSERT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_insert",
                    "INSERT", [api_role], None, true_expr,
                    existing=existing_pols, additive=additive,
                )
            if "UPDATE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_update",
                    "UPDATE", [api_role], true_expr, true_expr,
                    existing=existing_pols, additive=additive,
                )
            if "DELETE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_delete",
                    "DELETE", [api_role], true_expr, None,
                    existing=existing_pols, additive=additive,
                )
        elif key == ("policy", "config_secret"):
            dir_expr = sql.SQL("(SELECT ctx.task()) = 'directory'")
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], dir_expr, None,
                existing=existing_pols, additive=additive,
            )
        elif key == ("identity", "credential"):
            cred_expr = _task_in_expr(sql, api_tasks or ("signin",))
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], cred_expr, None,
                existing=existing_pols, additive=additive,
            )
        elif key == ("auth", "session"):
            owned_expr = _owned_read_expr(sql, tbl, cols)
            sel_del_expr = owned_expr + sql.SQL(" OR ") + _task_in_expr(sql, api_tasks)
            # a delete follows api.session_revoke's rule, never reading rights: the built-in administrator, the
            # account's own session, an account the caller may manage (enterprise.users RW and the subset rule), a task
            del_expr = sql.SQL(
                "(SELECT ctx.is_builtin_admin()) OR user_id = (SELECT ctx.user_id()) "
                "OR ctx.may_manage(user_id, 'enterprise.users') OR "
            ) + _task_in_expr(sql, api_tasks)
            own_upd_expr = sql.SQL("id = (SELECT ctx.session_id()) AND user_id = (SELECT ctx.user_id())")
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], sel_del_expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_update",
                "UPDATE", [api_role], own_upd_expr, own_upd_expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_delete",
                "DELETE", [api_role], del_expr, None,
                existing=existing_pols, additive=additive,
            )
        elif key == ("identity", "service_account_disable"):
            # the built-in administrator, or a caller whose role covers the key's (api.sa_disable checks it first)
            expr = sql.SQL(
                "(SELECT ctx.is_admin()) OR ctx.may_disable_service_account(service_account_id) OR "
            ) + _task_in_expr(sql, api_tasks)
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, expr,
                existing=existing_pols, additive=additive,
            )
        elif key == ("identity", "service_account_use"):
            expr = _task_in_expr(sql, api_tasks)
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, expr,
                existing=existing_pols, additive=additive,
            )
        elif key == ("auth", "session_revocation"):
            # as api.revocation_note: a signed-in user records the revocation of its own account's sessions
            write_expr = sql.SQL(
                "(SELECT ctx.at_least('manager', 'enterprise.users')) OR "
                "((SELECT ctx.kind()) = 'user' AND subject = (SELECT ctx.user_id())) OR "
            ) + _task_in_expr(sql, api_tasks)
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], true_expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, write_expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_update",
                "UPDATE", [api_role], write_expr, write_expr,
                existing=existing_pols, additive=additive,
            )
        elif key == ("ops", "note"):
            note_expr = sql.SQL("(SELECT ctx.kind()) IS NOT NULL AND NOT (SELECT ctx.restricted())")
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], note_expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, note_expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_update",
                "UPDATE", [api_role], note_expr, note_expr,
                existing=existing_pols, additive=additive,
            )
        elif key == ("ops", "acme_account") or key == ("audit", "siem_target"):
            expr = _task_in_expr(sql, api_tasks)
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_update",
                "UPDATE", [api_role], expr, expr,
                existing=existing_pols, additive=additive,
            )
        elif tbl.template == "capability":
            cap_expr = _task_in_expr(sql, api_tasks)
            if key == ("auth", "network_marker"):
                cap_expr = cap_expr + sql.SQL(" OR (SELECT ctx.is_admin())")
            _create_policy(
                cur, sql, schema, table, f"{table}_api_select",
                "SELECT", [api_role], cap_expr, None,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_insert",
                "INSERT", [api_role], None, cap_expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_update",
                "UPDATE", [api_role], cap_expr, cap_expr,
                existing=existing_pols, additive=additive,
            )
            _create_policy(
                cur, sql, schema, table, f"{table}_api_delete",
                "DELETE", [api_role], cap_expr, None,
                existing=existing_pols, additive=additive,
            )
        elif tbl.template == "owned":
            owned_expr = _owned_read_expr(sql, tbl, cols)
            if api_tasks:
                full_expr = owned_expr + sql.SQL(" OR ") + _task_in_expr(sql, api_tasks)
            else:
                full_expr = owned_expr
            owner_col = tbl.owner_column or ("user_id" if "user_id" in cols else "id")
            if owner_col in cols:
                ins_base = sql.SQL("(SELECT ctx.is_admin()) OR {} = (SELECT ctx.user_id())").format(
                    sql.Identifier(owner_col)
                )
            else:
                ins_base = sql.SQL("(SELECT ctx.is_admin())")
            ins_expr = (
                ins_base + sql.SQL(" OR ") + _task_in_expr(sql, api_tasks)
                if api_tasks
                else ins_base
            )
            if "SELECT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_select",
                    "SELECT", [api_role], full_expr, None,
                    existing=existing_pols, additive=additive,
                )
            if "INSERT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_insert",
                    "INSERT", [api_role], None, ins_expr,
                    existing=existing_pols, additive=additive,
                )
            if "UPDATE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_update",
                    "UPDATE", [api_role], full_expr, full_expr,
                    existing=existing_pols, additive=additive,
                )
            if "DELETE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_delete",
                    "DELETE", [api_role], full_expr, None,
                    existing=existing_pols, additive=additive,
                )
        else:
            fallback_expr = (
                _task_in_expr(sql, api_tasks)
                if api_tasks
                else sql.SQL("(SELECT ctx.is_admin())")
            )
            if "SELECT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_select",
                    "SELECT", [api_role], fallback_expr, None,
                    existing=existing_pols, additive=additive,
                )
            if "INSERT" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_insert",
                    "INSERT", [api_role], None, fallback_expr,
                    existing=existing_pols, additive=additive,
                )
            if "UPDATE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_update",
                    "UPDATE", [api_role], fallback_expr, fallback_expr,
                    existing=existing_pols, additive=additive,
                )
            if "DELETE" in api_cmds:
                _create_policy(
                    cur, sql, schema, table, f"{table}_api_delete",
                    "DELETE", [api_role], fallback_expr, None,
                    existing=existing_pols, additive=additive,
                )


def _visible_columns_for_level(tbl: _TableEntry, cols: list[str], level: str) -> list[str]:
    out: list[str] = []
    for col in cols:
        cls = tbl.columns.get(col, "public")
        if cls in ("secret", "secret_hash"):
            continue
        if cls == "internal" and level not in ("auditor", "admin"):
            continue
        if cls == "personal" and level == "auditor" and tbl.schema != "audit":
            continue
        out.append(col)
    return out


def _view_where_clause(sql: Any, tbl: _TableEntry, cols: list[str], level: str) -> Any:
    key = (tbl.schema, tbl.name)
    if level == "self":
        if key == ("audit", "event"):
            # one index-friendly predicate (event_open_id_ix); the verified context is the table policy's check
            return sql.SQL("NOT security")
        if key == ("audit", "condition"):
            return sql.SQL(
                "((NOT EXISTS (SELECT 1 FROM audit.kind k WHERE k.name = event_kind AND k.security)) "
                "AND (SELECT ctx.kind()) IS NOT NULL) "
                "OR (SELECT ctx.at_least('auditor', NULL))"
            )
        if key == ("ops", "note"):
            return sql.SQL("(SELECT ctx.is_admin()) OR (SELECT ctx.task()) = 'status'")
        if tbl.template == "owned":
            owner_col = tbl.owner_column
            if owner_col is None:
                if "user_id" in cols:
                    owner_col = "user_id"
                elif "owner_id" in cols:
                    owner_col = "owner_id"
                elif "service_account_id" in cols:
                    owner_col = "service_account_id"
                else:
                    owner_col = "id"
            if owner_col == "service_account_id" and key != ("identity", "service_account"):
                return sql.SQL(
                    "EXISTS (SELECT 1 FROM identity.service_account sa "
                    "WHERE sa.id = service_account_id "
                    "AND sa.owner_id = (SELECT ctx.user_id()))"
                )
            return sql.SQL("{} = (SELECT ctx.user_id())").format(sql.Identifier(owner_col))
        return sql.SQL("(SELECT ctx.kind()) IS NOT NULL")

    if level == "manager":
        scope = tbl.manager_scope or _DEFAULT_MANAGER_SCOPE
        return sql.SQL("(SELECT ctx.at_least('manager', {}))").format(sql.Literal(scope))
    if level == "auditor":
        return sql.SQL("(SELECT ctx.at_least('auditor', NULL))")
    if level == "admin":
        return sql.SQL("(SELECT ctx.at_least('admin', NULL))")
    return sql.SQL("false")


def _existing_view_columns(cur: Any, view_schema: str, view_name: str) -> list[str] | None:
    cur.execute(
        "SELECT a.attname::text "
        "  FROM pg_catalog.pg_attribute a "
        "  JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        " WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'v' "
        "   AND a.attnum > 0 AND NOT a.attisdropped "
        " ORDER BY a.attnum",
        (view_schema, view_name),
    )
    rows = [r[0] for r in cur.fetchall()]
    return rows if rows else None


# Each event view has a companion with the same rows and readers, ordered newest first: a newest-first page
# (ORDER BY id DESC LIMIT n) reads it and walks the partitions' id indexes backwards instead of sorting the trail.
EVENT_NEWEST_VIEW = "event_newest"


def _render_views(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    base_tables: dict[tuple[str, str], dict[str, Any]],
    table_cols: dict[tuple[str, str], list[str]],
    roles: dict[str, str],
    existing_schemas: set[str],
    schema_usage: dict[str, set[str]],
    *,
    additive: bool,
) -> None:
    views_role = roles["views"]
    active_v_schemas = [s for s in _VIEW_SCHEMAS.values() if s in existing_schemas]
    if not active_v_schemas:
        return

    # Collect view definitions: (v_schema, v_name) -> (tbl, level, readers, latest_only)
    view_specs: list[tuple[str, str, _TableEntry, str, list[str], bool]] = []
    seen_views: set[tuple[str, str]] = set()

    for key, tbl in manifest.tables.items():
        if key not in base_tables:
            continue
        level_readers: dict[str, list[str]] = {}
        level_aliases: dict[str, str] = {}
        for rd in tbl.reads:
            if rd.access != "views":
                continue
            for lvl in rd.levels:
                if lvl not in _VIEW_SCHEMAS:
                    continue
                if rd.view_alias and lvl not in level_aliases:
                    level_aliases[lvl] = rd.view_alias
                for rname in _expand_role_token(rd.role, roles):
                    lst = level_readers.setdefault(lvl, [])
                    if rname not in lst:
                        lst.append(rname)

        for lvl, readers in level_readers.items():
            v_schema = _VIEW_SCHEMAS[lvl]
            if v_schema not in existing_schemas:
                continue
            if key == ("policy", "document"):
                if lvl == "self":
                    v_name = level_aliases.get(lvl) or "policy"
                    latest_only = True
                else:
                    v_name = tbl.name
                    latest_only = False
            else:
                v_name = level_aliases.get(lvl) or tbl.view_name or tbl.name
                latest_only = False
            if (v_schema, v_name) not in seen_views:
                view_specs.append((v_schema, v_name, tbl, lvl, readers, latest_only))
                seen_views.add((v_schema, v_name))
            if key == ("audit", "event") and (v_schema, EVENT_NEWEST_VIEW) not in seen_views:
                view_specs.append((v_schema, EVENT_NEWEST_VIEW, tbl, lvl, readers, False))
                seen_views.add((v_schema, EVENT_NEWEST_VIEW))

    for v_schema in active_v_schemas:
        schema_usage.setdefault(v_schema, set()).add(views_role)
        cur.execute(
            sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                sql.Identifier(v_schema), sql.Identifier(views_role)
            )
        )

    # Ensure sw_views has USAGE on base schemas it reads before creating views
    needed_base_schemas = {spec[2].schema for spec in view_specs}
    if any(
        (spec[2].schema, spec[2].name) in (("identity", "service_account_cidr"), ("identity", "service_account_use"))
        for spec in view_specs
    ):
        needed_base_schemas.add("identity")
    for b_schema in sorted(needed_base_schemas):
        if b_schema in existing_schemas:
            schema_usage.setdefault(b_schema, set()).add(views_role)
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(b_schema), sql.Identifier(views_role)
                )
            )
    if "ctx" in existing_schemas:
        schema_usage.setdefault("ctx", set()).add(views_role)
        cur.execute(
            sql.SQL("GRANT USAGE ON SCHEMA ctx TO {}").format(sql.Identifier(views_role))
        )

    cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(views_role)))
    try:
        if not additive and "v_self" in existing_schemas and ("v_self", "document") not in seen_views:
            cur.execute(sql.SQL("DROP VIEW IF EXISTS v_self.document"))
        for v_schema, v_name, tbl, lvl, readers, latest_only in view_specs:
            cols = table_cols[(tbl.schema, tbl.name)]
            vis_cols = _visible_columns_for_level(tbl, cols, lvl)
            if not vis_cols:
                continue

            existing_vcols = _existing_view_columns(cur, v_schema, v_name)
            recreate = True
            if existing_vcols is not None and existing_vcols != vis_cols:
                if additive:
                    # Older release over newer schema: keep newer view intact and re-grant only
                    recreate = False
                else:
                    cur.execute(
                        sql.SQL("DROP VIEW {}.{}").format(
                            sql.Identifier(v_schema), sql.Identifier(v_name)
                        )
                    )

            if recreate:
                where_expr = _view_where_clause(sql, tbl, cols, lvl)
                if latest_only:
                    tail = sql.SQL(" ORDER BY version DESC LIMIT 1")
                elif (tbl.schema, tbl.name) == ("audit", "event"):
                    # a security-barrier view is planned on its own, without the reader's ORDER BY ... LIMIT: ordered
                    # here, a feed page (id > cursor ORDER BY id LIMIT n) merges the partitions' id indexes and stops
                    # at n rows, instead of sorting every event past the cursor; the newest-first page reads the
                    # companion view ordered the other way (EVENT_NEWEST_VIEW), the same rows walked backwards
                    tail = sql.SQL(" ORDER BY id DESC" if v_name == EVENT_NEWEST_VIEW else " ORDER BY id")
                else:
                    tail = sql.SQL("")
                cur.execute(
                    sql.SQL(
                        "CREATE OR REPLACE VIEW {}.{} WITH (security_barrier = true) AS "
                        "SELECT {} FROM {}.{} WHERE {}{}"
                    ).format(
                        sql.Identifier(v_schema),
                        sql.Identifier(v_name),
                        sql.SQL(", ").join(sql.Identifier(c) for c in vis_cols),
                        sql.Identifier(tbl.schema),
                        sql.Identifier(tbl.name),
                        where_expr,
                        tail,
                    )
                )

            if not additive:
                cur.execute(
                    sql.SQL("REVOKE ALL ON {}.{} FROM PUBLIC").format(
                        sql.Identifier(v_schema), sql.Identifier(v_name)
                    )
                )
            if readers:
                cur.execute(
                    sql.SQL("GRANT SELECT ON {}.{} TO {}").format(
                        sql.Identifier(v_schema),
                        sql.Identifier(v_name),
                        sql.SQL(", ").join(sql.Identifier(r) for r in readers),
                    )
                )
                for r in readers:
                    schema_usage.setdefault(v_schema, set()).add(r)
    finally:
        cur.execute(sql.SQL("RESET ROLE"))

    for v_schema in active_v_schemas:
        cur.execute(
            sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                sql.Identifier(v_schema), sql.Identifier(views_role)
            )
        )


def _fetch_functions(cur: Any) -> list[dict[str, Any]]:
    """Fetch all non-trigger functions in non-system schemas with owner and arg types."""
    cur.execute(
        "SELECT p.oid, n.nspname::text, p.proname::text, r.rolname::text, "
        "       COALESCE(array_agg( "
        "         CASE WHEN ty.typelem <> 0 AND ty.typlen = -1 AND left(ty.typname, 1) = '_' "
        "              THEN ARRAY[eln.nspname::text, el.typname::text, '1'] "
        "              ELSE ARRAY[tyn.nspname::text, ty.typname::text, '0'] "
        "         END ORDER BY u.ord "
        "       ) FILTER (WHERE u.arg_oid IS NOT NULL), ARRAY[]::text[]) AS arg_specs "
        "  FROM pg_catalog.pg_proc p "
        "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "  JOIN pg_catalog.pg_roles r ON r.oid = p.proowner "
        "  LEFT JOIN LATERAL unnest(p.proargtypes) WITH ORDINALITY AS u(arg_oid, ord) ON true "
        "  LEFT JOIN pg_catalog.pg_type ty ON ty.oid = u.arg_oid "
        "  LEFT JOIN pg_catalog.pg_namespace tyn ON tyn.oid = ty.typnamespace "
        "  LEFT JOIN pg_catalog.pg_type el ON el.oid = ty.typelem AND ty.typelem <> 0 "
        "  LEFT JOIN pg_catalog.pg_namespace eln ON eln.oid = el.typnamespace "
        " WHERE n.nspname NOT LIKE 'pg_%' "
        "   AND n.nspname <> 'information_schema' "
        "   AND p.prokind = 'f' "
        "   AND p.prorettype <> 'pg_catalog.trigger'::regtype "
        " GROUP BY p.oid, n.nspname, p.proname, r.rolname "
        " ORDER BY n.nspname, p.proname, p.oid"
    )
    out: list[dict[str, Any]] = []
    for oid, nsp, name, owner, arg_specs in cur.fetchall():
        # psycopg returns 2D text[] as list[list[str]] or empty list
        args: list[tuple[str, str, bool]] = []
        if arg_specs:
            for item in arg_specs:
                args.append((item[0], item[1], item[2] == "1"))
        out.append({
            "oid": oid,
            "schema": nsp,
            "name": name,
            "owner": owner,
            "args": tuple(args),
        })
    return out


def _compose_func_signature(sql: Any, schema: str, name: str, args: tuple[tuple[str, str, bool], ...]) -> Any:
    arg_parts: list[Any] = []
    for t_schema, t_name, is_arr in args:
        base = sql.SQL("{}.{}").format(sql.Identifier(t_schema), sql.Identifier(t_name))
        arg_parts.append(base + sql.SQL("[]") if is_arr else base)
    return sql.SQL("{}.{}({})").format(
        sql.Identifier(schema),
        sql.Identifier(name),
        sql.SQL(", ").join(arg_parts),
    )


def _render_function_grants(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    roles: dict[str, str],
    existing_roles: set[str],
    schema_usage: dict[str, set[str]],
    *,
    additive: bool,
) -> None:
    """Apply all function EXECUTE grants under SET ROLE <owning_definer> before RESET ROLE."""
    if manifest.functions:
        desired: dict[tuple[str, str], set[str]] = {}
        for fn in manifest.functions:
            key = (fn.schema, fn.name)
            if key in _INTERNAL_CTX_FUNCS:
                continue
            tgt = desired.setdefault(key, set())
            for tok in fn.grantees:
                norm = _normalize_role_key(tok)
                if fn.schema == "api" and norm in _READ_ONLY_KEYS:
                    continue
                tgt.add(norm)
    else:
        desired = {k: set(v) for k, v in _BUILTIN_FUNCTION_GRANTS.items()}

    for tbl in manifest.tables.values():
        for wr in tbl.writes:
            if wr.access not in ("api", "function"):
                continue
            rkey = _normalize_role_key(wr.role)
            for fn_ref in wr.functions:
                if "." in fn_ref:
                    f_schema, f_name = fn_ref.split(".", 1)
                elif wr.access == "api":
                    f_schema, f_name = "api", fn_ref
                else:
                    continue
                if (f_schema, f_name) in _INTERNAL_CTX_FUNCS:
                    continue
                if f_schema == "api" and rkey in _READ_ONLY_KEYS:
                    continue
                desired.setdefault((f_schema, f_name), set()).add(rkey)
        for rd in tbl.reads:
            if rd.access != "function":
                continue
            rkey = _normalize_role_key(rd.role)
            for fn_ref in rd.functions:
                if "." not in fn_ref:
                    continue
                f_schema, f_name = fn_ref.split(".", 1)
                if (f_schema, f_name) in _INTERNAL_CTX_FUNCS:
                    continue
                if f_schema == "api" and rkey in _READ_ONLY_KEYS:
                    continue
                desired.setdefault((f_schema, f_name), set()).add(rkey)

    # Hard invariants: internal ctx functions NEVER granted; read roles NEVER get api.*
    for internal_key in _INTERNAL_CTX_FUNCS:
        desired[internal_key] = set()
    for (f_schema, f_name), rkeys in list(desired.items()):
        if f_schema == "api":
            rkeys.difference_update(_READ_ONLY_KEYS)

    owner_role = roles["owner"]
    all_managed_roles = [roles[k] for k in (*_DEFINER_KEYS, *_PROCESS_KEYS) if roles[k] in existing_roles]

    funcs_by_owner: dict[str, list[dict[str, Any]]] = {}
    for fn_info in _fetch_functions(cur):
        funcs_by_owner.setdefault(fn_info["owner"], []).append(fn_info)

    for fn_owner, fn_list in funcs_by_owner.items():
        need_switch = fn_owner != owner_role
        if need_switch and fn_owner not in existing_roles:
            continue
        if need_switch:
            cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(fn_owner)))
        try:
            for fn_info in fn_list:
                fkey = (fn_info["schema"], fn_info["name"])
                if fkey not in desired:
                    # In additive mode, do not touch unknown functions from newer releases
                    continue
                sig = _compose_func_signature(sql, fn_info["schema"], fn_info["name"], fn_info["args"])
                target_role_names = sorted({
                    roles[rk] if rk in roles else rk
                    for rk in desired[fkey]
                    if (roles[rk] if rk in roles else rk) in existing_roles
                    and (roles[rk] if rk in roles else rk) != fn_owner
                })

                if not additive:
                    cur.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC").format(sig))
                    revoke_from = [
                        r for r in all_managed_roles
                        if r != fn_owner and r not in target_role_names
                    ]
                    if revoke_from:
                        cur.execute(
                            sql.SQL("REVOKE EXECUTE ON FUNCTION {} FROM {}").format(
                                sig,
                                sql.SQL(", ").join(sql.Identifier(r) for r in revoke_from),
                            )
                        )
                elif fkey in _INTERNAL_CTX_FUNCS:
                    cur.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC").format(sig))

                if target_role_names:
                    cur.execute(
                        sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(
                            sig,
                            sql.SQL(", ").join(sql.Identifier(r) for r in target_role_names),
                        )
                    )
                    for rname in target_role_names:
                        schema_usage.setdefault(fn_info["schema"], set()).add(rname)
        finally:
            if need_switch:
                cur.execute(sql.SQL("RESET ROLE"))


def _render_schema_usage(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    roles: dict[str, str],
    existing_schemas: set[str],
    existing_roles: set[str],
    schema_usage: dict[str, set[str]],
    *,
    additive: bool,
) -> None:
    owner_role = roles["owner"]
    backup_role = roles["backup"]

    # Always include schema USAGE for backup on backed-up schemas (never backup="none")
    for sname, sentry in manifest.schemas.items():
        if sname not in existing_schemas:
            continue
        if sentry.backup in ("data", "schema-only"):
            schema_usage.setdefault(sname, set()).add(backup_role)

    # Always ensure all 7 login roles have USAGE on restore_state and ops
    for sname in ("restore_state", "ops"):
        if sname in existing_schemas:
            for k in _LOGIN_KEYS:
                schema_usage.setdefault(sname, set()).add(roles[k])

    # Always ensure sw_ctx has USAGE on ctx/auth/policy/identity/ops, and sw_api on api
    for sname in ("ctx", "auth", "policy", "identity", "ops"):
        if sname in existing_schemas:
            schema_usage.setdefault(sname, set()).add(roles["ctx"])
    if "api" in existing_schemas:
        schema_usage.setdefault("api", set()).add(roles["api"])

    # Never grant read-only roles USAGE on api
    if "api" in schema_usage:
        for rk in _READ_ONLY_KEYS:
            schema_usage["api"].discard(roles[rk])

    managed_schemas = sorted(
        (set(manifest.schemas) | set(_VIEW_SCHEMAS.values()) | {"restore_state", "ctx", "api"})
        & existing_schemas
    )
    non_owner_roles = [
        roles[k] for k in (*_DEFINER_KEYS, *_PROCESS_KEYS)
        if roles[k] != owner_role and roles[k] in existing_roles
    ]

    for sname in managed_schemas:
        if not additive:
            cur.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(sql.Identifier(sname)))
            if non_owner_roles:
                cur.execute(
                    sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(
                        sql.Identifier(sname),
                        sql.SQL(", ").join(sql.Identifier(r) for r in non_owner_roles),
                    )
                )
        grantees = sorted(
            r for r in schema_usage.get(sname, set())
            if r != owner_role and r in existing_roles
        )
        if grantees:
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(sname),
                    sql.SQL(", ").join(sql.Identifier(r) for r in grantees),
                )
            )
        sentry = manifest.schemas.get(sname)
        if sentry and sentry.backup in ("data", "schema-only") and backup_role in existing_roles:
            cur.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                    "GRANT SELECT ON TABLES TO {}"
                ).format(
                    sql.Identifier(owner_role),
                    sql.Identifier(sname),
                    sql.Identifier(backup_role),
                )
            )


def _render_autovacuum(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    base_tables: dict[tuple[str, str], dict[str, Any]],
) -> None:
    for key, tbl in manifest.tables.items():
        if tbl.vacuum != "churn":
            continue
        info = base_tables.get(key)
        if not info or info["relkind"] != "r":
            continue
        ff = tbl.fillfactor if tbl.fillfactor is not None else _CHURN_FILLFACTOR.get(key, 80)
        cur.execute(
            sql.SQL(
                "ALTER TABLE {}.{} SET ("
                "fillfactor = {}, "
                "autovacuum_vacuum_scale_factor = 0.02, "
                "autovacuum_vacuum_threshold = 200, "
                "autovacuum_analyze_scale_factor = 0.05, "
                "autovacuum_vacuum_cost_delay = 2)"
            ).format(
                sql.Identifier(tbl.schema),
                sql.Identifier(tbl.name),
                sql.Literal(int(ff)),
            )
        )


def _month_bounds(year: int, month: int) -> tuple[str, str, str]:
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    suffix = f"y{year:04d}m{month:02d}"
    return (suffix, start.isoformat(), end.isoformat())


def _render_partitions(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    base_tables: dict[tuple[str, str], dict[str, Any]],
    roles: dict[str, str],
    existing_roles: set[str],
    *,
    additive: bool,
) -> None:
    now = datetime.now(timezone.utc)
    owner_role = roles["owner"]
    backup_role = roles["backup"]
    non_owner_non_backup = [
        roles[k] for k in (*_DEFINER_KEYS, *_PROCESS_KEYS)
        if roles[k] not in (owner_role, backup_role) and roles[k] in existing_roles
    ]

    for key, tbl in manifest.tables.items():
        if tbl.partition != "month":
            continue
        info = base_tables.get(key)
        if not info or info["relkind"] != "p":
            continue

        backed_up = _effective_backup(manifest, tbl) != "none"
        for offset in range(4):  # current month + 3 months ahead
            total_months = (now.year * 12 + (now.month - 1)) + offset
            y, m = divmod(total_months, 12)
            m += 1
            suffix, start_iso, end_iso = _month_bounds(y, m)
            part_name = f"{tbl.name}_{suffix}"
            cur.execute(
                sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {}.{} PARTITION OF {}.{} "
                    "FOR VALUES FROM ({}) TO ({})"
                ).format(
                    sql.Identifier(tbl.schema),
                    sql.Identifier(part_name),
                    sql.Identifier(tbl.schema),
                    sql.Identifier(tbl.name),
                    sql.Literal(start_iso),
                    sql.Literal(end_iso),
                )
            )

        # Enforce strict partition ACLs on all partitions of this parent
        cur.execute(
            "SELECT cn.nspname::text, ch.relname::text "
            "  FROM pg_catalog.pg_inherits i "
            "  JOIN pg_catalog.pg_class p ON p.oid = i.inhparent "
            "  JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace "
            "  JOIN pg_catalog.pg_class ch ON ch.oid = i.inhrelid "
            "  JOIN pg_catalog.pg_namespace cn ON cn.oid = ch.relnamespace "
            " WHERE pn.nspname = %s AND p.relname = %s",
            (tbl.schema, tbl.name),
        )
        for p_schema, p_name in cur.fetchall():
            cur.execute(
                sql.SQL("REVOKE ALL ON TABLE {}.{} FROM PUBLIC").format(
                    sql.Identifier(p_schema), sql.Identifier(p_name)
                )
            )
            if not additive and non_owner_non_backup:
                cur.execute(
                    sql.SQL("REVOKE ALL ON TABLE {}.{} FROM {}").format(
                        sql.Identifier(p_schema),
                        sql.Identifier(p_name),
                        sql.SQL(", ").join(sql.Identifier(r) for r in non_owner_non_backup),
                    )
                )
            if backed_up and backup_role in existing_roles:
                cur.execute(
                    sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                        sql.Identifier(p_schema),
                        sql.Identifier(p_name),
                        sql.Identifier(backup_role),
                    )
                )


def _declared_manager_scopes(manifest: _Manifest) -> list[str]:
    """The manager scopes the manifest declares: each table's manager-scope, and the default of tables without one."""
    scopes = {tbl.manager_scope for tbl in manifest.tables.values() if tbl.manager_scope}
    scopes.add(_DEFAULT_MANAGER_SCOPE)
    return sorted(scopes)


def _render_manager_scopes(cur: Any, manifest: _Manifest, *, additive: bool) -> None:
    """Write the declared manager scopes to policy.function.manager_scope, the only functions ctx._at_least_p admits
    at the manager tier (so ctx.visible_users lists other accounts for these alone). Additive mode only adds."""
    if "manager_scope" not in _table_columns(cur, "policy", "function"):
        return
    scopes = _declared_manager_scopes(manifest)
    if additive:
        cur.execute(
            "UPDATE policy.function SET manager_scope = true WHERE name = ANY(%s) AND NOT manager_scope",
            (scopes,),
        )
        return
    cur.execute(
        "UPDATE policy.function SET manager_scope = (name = ANY(%s)) "
        "WHERE manager_scope IS DISTINCT FROM (name = ANY(%s))",
        (scopes, scopes),
    )


_CREATE_POLICY_RE = re.compile(r'^CREATE POLICY ("(?:[^"]|"")+"|[a-z_][a-z0-9_]*) ON ')


class _PolicyRecorder:
    """A cursor stand-in for check_rls_gate: _render_table_grants_and_rls runs against it to name the policies it would
    create, each with its CREATE POLICY statement. Catalogue reads (plain SELECT text) go to the real cursor; every
    other statement is recorded, never run."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur
        self.policy_names: set[str] = set()
        self.statements: dict[str, str] = {}

    def execute(self, query: Any, params: Any = None) -> None:
        if isinstance(query, str):
            if query.lstrip().upper().startswith("SELECT"):
                self._cur.execute(query, params)
            return
        text = query.as_string(self._cur)
        m = _CREATE_POLICY_RE.match(text)
        if m:
            name = m.group(1)
            if name.startswith('"'):
                name = name[1:-1].replace('""', '"')
            self.policy_names.add(name)
            self.statements[name] = text

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


def _expected_policies(
    cur: Any, sql: Any, manifest: _Manifest, tbl: _TableEntry, cols: list[str], roles: dict[str, str],
) -> dict[str, str]:
    """The policies apply_manifest (non-additive) creates on `tbl`: name -> CREATE POLICY statement."""
    rec = _PolicyRecorder(cur)
    _render_table_grants_and_rls(rec, sql, manifest, tbl, cols, roles, {}, additive=False)
    return rec.statements


_GATE_PROBE_POLICY = "sw_rls_gate_probe"


def _policy_differs(conn: Any, schema: str, table: str, name: str, statement: str) -> bool:
    """True when the live policy `name` on schema.table is not what `statement` creates: its command, roles, kind or
    either expression differ. The statement is run under a probe name in a transaction that is always rolled back, so
    PostgreSQL itself writes both in the same form; nothing of it stays."""
    probe = _CREATE_POLICY_RE.sub(f"CREATE POLICY {_GATE_PROBE_POLICY} ON ", statement, count=1)
    with conn.transaction(force_rollback=True):
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(probe)
            cur.execute(
                "SELECT policyname::text, permissive, "
                "       ARRAY(SELECT r FROM unnest(roles) r ORDER BY r)::text[], cmd, qual, with_check "
                "  FROM pg_catalog.pg_policies "
                " WHERE schemaname = %s AND tablename = %s AND policyname IN (%s, %s)",
                (schema, table, name, _GATE_PROBE_POLICY),
            )
            got = {row[0]: tuple(row[1:]) for row in cur.fetchall()}
    return got.get(name) != got.get(_GATE_PROBE_POLICY)


def ensure_partitions(conn: Any) -> None:
    """Create monthly partitions (current + 3 months ahead) and enforce strict partition ACLs."""
    from psycopg import sql

    manifest = _load_manifest()
    with conn.cursor() as cur:
        roles = _resolve_roles(cur)
        existing_roles = _existing_pg_roles(cur)
        base_tables = _existing_base_tables(cur)
        _render_partitions(
            cur,
            sql,
            manifest,
            base_tables,
            roles,
            existing_roles,
            additive=False,
        )


def apply_manifest(conn: Any, *, additive: bool = False) -> None:
    """Render schema USAGE, table grants, forced RLS, policies, views, functions, vacuum, and partitions.

    When ``additive=True`` (older release running over a newer schema, §9.2),
    never drops policies/views or revokes privileges; only applies missing
    grants, policies, views, and partitions for objects named in this manifest.
    """
    from psycopg import sql

    manifest = _load_manifest()
    with conn.cursor() as cur:
        roles = _resolve_roles(cur)
        existing_roles = _existing_pg_roles(cur)
        existing_schemas = _existing_schemas(cur)
        base_tables = _existing_base_tables(cur)
        table_cols: dict[tuple[str, str], list[str]] = {
            key: _table_columns(cur, key[0], key[1])
            for key in manifest.tables
            if key in base_tables
        }

        _set_role_default_privs(cur, roles, existing_roles, sql)

        schema_usage: dict[str, set[str]] = {}

        # Render tables, forced RLS, and policies
        for key, tbl in manifest.tables.items():
            if key not in base_tables:
                continue
            _render_table_grants_and_rls(
                cur, sql, manifest, tbl, table_cols[key], roles, schema_usage,
                additive=additive,
            )

        # Render function EXECUTE grants before views (views reference ctx.*)
        _render_function_grants(
            cur, sql, manifest, roles, existing_roles, schema_usage,
            additive=additive,
        )

        # Render security-barrier views under SET ROLE sw_views
        _render_views(
            cur, sql, manifest, base_tables, table_cols, roles,
            existing_schemas, schema_usage, additive=additive,
        )

        # Finalize schema USAGE grants and default backup privileges
        _render_schema_usage(
            cur, sql, manifest, roles, existing_schemas, existing_roles,
            schema_usage, additive=additive,
        )

        # Autovacuum tuning on churn tables
        _render_autovacuum(cur, sql, manifest, base_tables)

        # The declared manager scopes (ctx._at_least_p)
        _render_manager_scopes(cur, manifest, additive=additive)

    # Monthly partitions and strict partition ACLs
    ensure_partitions(conn)

    # The installer's first policy version, when the database has none yet
    ensure_installer_policy(conn)


def ensure_installer_policy(conn: Any) -> int | None:
    """Write the first `policy.document` version (actor_type 'installer', today's defaults) when none exists.

    Runs as sw_owner at the end of every render, so a freshly provisioned cluster (migrate) and the test template
    (`build_template_db`) start from the same first policy. A database that already holds a version is left as is.
    Returns the new version, or None when nothing was written.
    """
    from .repos import policy as policy_repo

    with conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('policy.document') IS NOT NULL AND to_regclass('policy.device_role') IS NOT NULL"
        )
        row = cur.fetchone()
        if not (row and row[0]):
            return None
        return policy_repo.ensure_installer_version(cur)


def check_rls_gate(conn: Any) -> None:
    """Enforce the end-of-migrate RLS, manifest, partition ACL, and view barrier gate (§3.5).

    Raises ``RoleCheckError`` on any violation so the migration transaction rolls back.
    """
    manifest = _load_manifest()
    violations: list[str] = []

    from . import remote

    with conn.cursor() as cur:
        roles = _resolve_roles(cur)
        base_tables_now = _existing_base_tables(cur)
        owner_role = roles["owner"]
        backup_role = roles["backup"]
        views_role = roles["views"]
        ctx_role = roles["ctx"]

        # 1. Every base table in every sw_owner-owned schema must be in manifest, forced RLS, with policies
        cur.execute(
            "SELECT n.nspname::text, c.relname::text, c.relrowsecurity, c.relforcerowsecurity, "
            "       (SELECT count(*) FROM pg_catalog.pg_policies pol "
            "         WHERE pol.schemaname = n.nspname AND pol.tablename = c.relname) AS pol_count "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "  JOIN pg_catalog.pg_roles nr ON nr.oid = n.nspowner "
            " WHERE c.relkind IN ('r', 'p') "
            "   AND NOT c.relispartition "
            "   AND nr.rolname = %s "
            "   AND n.nspname NOT LIKE 'pg_%%' "
            "   AND n.nspname <> 'information_schema' "
            " ORDER BY n.nspname, c.relname",
            (owner_role,),
        )
        for nsp, rel, rls, force_rls, pol_count in cur.fetchall():
            key = (nsp, rel)
            if key not in manifest.tables:
                violations.append(f"unmanifested table {nsp}.{rel}")
                continue
            if not rls:
                violations.append(f"RLS not enabled on {nsp}.{rel}")
            if not force_rls:
                violations.append(f"FORCE RLS not enabled on {nsp}.{rel}")
            if pol_count < 1:
                violations.append(f"no RLS policies on {nsp}.{rel}")

        # 2. Child partitions must grant only owner and (optionally) backup — never PUBLIC or other roles
        cur.execute(
            "SELECT n.nspname::text, c.relname::text, "
            "       COALESCE( "
            "         (SELECT array_agg(DISTINCT COALESCE(gr.rolname::text, 'PUBLIC')) "
            "            FROM pg_catalog.aclexplode(c.relacl) ax "
            "            LEFT JOIN pg_catalog.pg_roles gr ON gr.oid = ax.grantee), "
            "         ARRAY[]::text[] "
            "       ) AS grantees "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "  JOIN pg_catalog.pg_roles nr ON nr.oid = n.nspowner "
            " WHERE c.relispartition "
            "   AND c.relkind IN ('r', 'p') "
            "   AND nr.rolname = %s "
            " ORDER BY n.nspname, c.relname",
            (owner_role,),
        )
        allowed_part_grantees = {owner_role, backup_role}
        for nsp, rel, grantees in cur.fetchall():
            bad = [g for g in (grantees or []) if g not in allowed_part_grantees]
            if bad:
                violations.append(f"partition {nsp}.{rel} has disallowed ACL grantees: {sorted(bad)}")

        # 3. Every view in v_self/v_manager/v_auditor/v_admin must be owned by sw_views with security_barrier=true
        cur.execute(
            "SELECT n.nspname::text, c.relname::text, r.rolname::text, c.reloptions "
            "  FROM pg_catalog.pg_class c "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "  JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            " WHERE c.relkind = 'v' "
            "   AND n.nspname = ANY(%s) "
            " ORDER BY n.nspname, c.relname",
            (list(_VIEW_SCHEMAS.values()),),
        )
        for nsp, rel, v_owner, relopts in cur.fetchall():
            if v_owner != views_role:
                violations.append(f"view {nsp}.{rel} owned by {v_owner}, expected {views_role}")
            opts = set(relopts or ())
            if "security_barrier=true" not in opts:
                violations.append(f"view {nsp}.{rel} lacks security_barrier=true")

        # 4. Internal ctx._mac / ctx._set / ctx._get / ctx._*_p must never be granted externally or to PUBLIC
        cur.execute(
            "SELECT n.nspname::text, p.proname::text, "
            "       (p.proacl IS NULL) AS acl_is_null, "
            "       pg_catalog.has_function_privilege('public', p.oid, 'EXECUTE') AS public_exec, "
            "       COALESCE( "
            "         (SELECT array_agg(DISTINCT COALESCE(gr.rolname::text, 'PUBLIC')) "
            "            FROM pg_catalog.aclexplode(p.proacl) ax "
            "            LEFT JOIN pg_catalog.pg_roles gr ON gr.oid = ax.grantee), "
            "         ARRAY[]::text[] "
            "       ) AS grantees "
            "  FROM pg_catalog.pg_proc p "
            "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            " WHERE n.nspname = 'ctx' AND p.proname = ANY(%s)",
            (sorted(name for nsp, name in _INTERNAL_CTX_FUNCS if nsp == "ctx"),),
        )
        for nsp, fname, acl_is_null, public_exec, grantees in cur.fetchall():
            if acl_is_null or public_exec:
                violations.append(
                    f"internal function {nsp}.{fname} allows PUBLIC EXECUTE"
                )
            bad = [g for g in (grantees or []) if g != ctx_role]
            if bad:
                violations.append(f"internal function {nsp}.{fname} granted to {sorted(bad)}")

        # 5. Every table carries exactly the policies apply_manifest renders: a missing one, one added by hand, or one
        #    whose command, roles or expressions were changed under its own name
        from psycopg import sql

        for key, tbl in manifest.tables.items():
            if key not in base_tables_now:
                continue
            expected = _expected_policies(cur, sql, manifest, tbl, _table_columns(cur, key[0], key[1]), roles)
            actual = _existing_policies(cur, key[0], key[1])
            for name in sorted(set(expected) - actual):
                violations.append(f"missing RLS policy {name} on {key[0]}.{key[1]}")
            for name in sorted(actual - set(expected)):
                violations.append(f"unexpected RLS policy {name} on {key[0]}.{key[1]}")
            for name in sorted(actual & set(expected)):
                if _policy_differs(conn, key[0], key[1], name, expected[name]):
                    violations.append(f"RLS policy {name} on {key[0]}.{key[1]} differs from the manifest")

        # 6. The manager scopes in policy.function are exactly the manifest's (ctx._at_least_p admits no other)
        if "manager_scope" in _table_columns(cur, "policy", "function"):
            cur.execute("SELECT name FROM policy.function WHERE manager_scope")
            marked = {row[0] for row in cur.fetchall()}
            declared = set(_declared_manager_scopes(manifest))
            for name in sorted(declared - marked):
                violations.append(f"manager scope {name} not marked in policy.function")
            for name in sorted(marked - declared):
                violations.append(f"undeclared manager scope {name} in policy.function")
        else:
            violations.append("policy.function has no manager_scope column")

        # 7. No login role (nor PUBLIC) may take advisory locks or touch large objects, but the transaction-scoped lock
        #    for the login roles in remote.XACT_LOCK_ROLE_KEYS (remote.render_catalog_acl)
        login_roles = sorted({roles[k] for k in _LOGIN_KEYS})
        cur.execute(
            "SELECT p.oid::regprocedure::text, 'PUBLIC' "
            "  FROM pg_catalog.pg_proc p "
            " WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.proname = ANY(%s) "
            "   AND pg_catalog.has_function_privilege('public', p.oid, 'EXECUTE') "
            "UNION ALL "
            "SELECT p.oid::regprocedure::text, r.rolname::text "
            "  FROM pg_catalog.pg_proc p, pg_catalog.pg_roles r "
            " WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.proname = ANY(%s) "
            "   AND r.rolname = ANY(%s) "
            "   AND pg_catalog.has_function_privilege(r.oid, p.oid, 'EXECUTE') "
            "   AND NOT (r.rolname = ANY(%s) AND p.oid = %s::regprocedure) "
            " ORDER BY 1, 2",
            (
                list(remote.CATALOG_REVOKED_FUNCTIONS),
                list(remote.CATALOG_REVOKED_FUNCTIONS),
                login_roles,
                [roles[k] for k in remote.XACT_LOCK_ROLE_KEYS],
                remote.XACT_LOCK_FUNCTION,
            ),
        )
        for fn_sig, grantee in cur.fetchall():
            violations.append(f"{grantee} may execute {fn_sig}")

    if violations:
        raise RoleCheckError("RLS gate failed: " + "; ".join(violations))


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


def _seed_default_process_roles(cur: Any) -> None:
    cur.execute(
        "SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'ops' AND c.relname = 'process_role' AND c.relkind = 'r'"
    )
    if not cur.fetchone():
        return
    for proc in _PROCESS_KEYS:
        cur.execute(
            "INSERT INTO ops.process_role (process, role) VALUES (%s, %s) "
            "ON CONFLICT (process) DO NOTHING",
            (proc, f"sw_{proc}"),
        )


def build_template_db(
    conn: Any,
    *,
    migrations_dir: Path | None = None,
    up_to: int | None = None,
) -> None:
    """Build a test template database in one transaction with zero dependency on migrate.py.

    Executes sorted SQL migrations from ``migrations_dir``, seeds ``ops.process_role``
    and a random test HMAC key in ``ctx.key``, renders the manifest (which writes the installer's first policy
    version, as on a freshly provisioned cluster), and runs ``check_rls_gate``.
    """
    from psycopg import sql

    mig_dir = Path(migrations_dir) if migrations_dir is not None else _DEFAULT_MIGRATIONS
    migrations = _discover_migrations(mig_dir, up_to)

    with conn.transaction():
        max_ver = 0
        with conn.cursor() as cur:
            for ver, path in migrations:
                raw = path.read_bytes()
                digest = hashlib.sha256(raw).digest()
                text = raw.decode("utf-8")
                kind, release = _parse_migration_meta(text)
                cur.execute(sql.SQL(text))
                max_ver = max(max_ver, ver)
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'ops' AND c.relname = 'schema_migration' AND c.relkind = 'r'"
                )
                if cur.fetchone():
                    cur.execute(
                        "INSERT INTO ops.schema_migration (version, name, kind, sha256, release) "
                        "VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (version) DO NOTHING",
                        (ver, path.name, kind, digest, release),
                    )

            if max_ver > 0:
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'ops' AND c.relname = 'schema_state' AND c.relkind = 'r'"
                )
                if cur.fetchone():
                    cur.execute(
                        "INSERT INTO ops.schema_state (singleton, version, compatible_from) "
                        "VALUES (true, %s, %s) "
                        "ON CONFLICT (singleton) DO UPDATE "
                        "SET version = EXCLUDED.version, "
                        "    compatible_from = EXCLUDED.compatible_from, "
                        "    updated_at = now()",
                        (max_ver, max_ver),
                    )

            _seed_default_process_roles(cur)
            _seed_test_context_key(cur)

            # Check whether ctx.is_admin exists (0002_ctx_rls.sql applied) before rendering policies/views
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'ctx' AND p.proname = 'is_admin'"
            )
            has_ctx = cur.fetchone() is not None

        if has_ctx:
            apply_manifest(conn)
            check_rls_gate(conn)
