"""PostgreSQL role resolution, catalog inspection, and manager-scope rendering."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .manifests import _Manifest, _normalize_role_key

_PROCESS_KEYS: tuple[str, ...] = (    # runtime login roles: the ops.process names
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
    "inventory_r",
    "inventory_w",
)
_DEFINER_KEYS: tuple[str, ...] = ("owner", "views", "ctx", "mint", "api")
_LOGIN_KEYS: tuple[str, ...] = (    # every role a process logs in as, the owner included
    "owner",
    "service_r",
    "service_w",
    "web_r",
    "helper_r",
    "helper_w",
    "backup",
    "inventory_r",
    "inventory_w",
)
# login roles whose sessions are read-only
_READ_ONLY_KEYS: frozenset[str] = frozenset({"service_r", "web_r", "helper_r", "backup", "inventory_r"})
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


def _resolve_roles(cur: Any, manifest: _Manifest) -> dict[str, str]:
    """Map logical role keys (owner, service_r, ...) to PostgreSQL role names.

    An optional role the server does not have is left out, so nothing is rendered for it. Every other role stays in
    the map whether or not it exists: a statement that names a missing one fails."""
    from ..migrate import _configured_roles    # here: migrate imports the renderer

    configured = _configured_roles()    # database.xml's names, which a remote server's DBA may have chosen
    roles: dict[str, str] = {k: configured[k] for k in (*_DEFINER_KEYS, *_PROCESS_KEYS)}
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
    if manifest.optional_roles:
        existing = _existing_pg_roles(cur)
        for key in manifest.optional_roles:
            if key in roles and roles[key] not in existing:
                del roles[key]
    return roles


def _present_roles(keys: Iterable[str], roles: dict[str, str]) -> list[str]:
    """The role names of `keys`, without the optional roles that _resolve_roles left out."""
    return [roles[key] for key in keys if key in roles]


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
        return _present_roles(_LOGIN_KEYS, roles)
    if norm in roles:
        return [roles[norm]]
    if norm in _PROCESS_KEYS:
        return []    # an optional role this server does not have
    return [token]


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
