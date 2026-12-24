"""Declarative table RLS specification (`TableRlsSpec`), uniform policy renderer, and RLS gate."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from .grants import _grant_table_cmd
from .manifests import RoleCheckError, _Manifest, _OpSpec, _TableEntry, _effective_backup, _load_manifest, _normalize_role_key
from .roles import (
    _API_CONFIG_READ_TABLES,
    _CTX_READ_TABLES,
    _DEFINER_KEYS,
    _INTERNAL_CTX_FUNCS,
    _LOGIN_KEYS,
    _MINT_SELECT_TABLES,
    _PROCESS_KEYS,
    _SELF_CHECK_TABLES,
    _VIEW_SCHEMAS,
    _declared_manager_scopes,
    _existing_base_tables,
    _existing_policies,
    _expand_role_token,
    _present_roles,
    _resolve_roles,
    _table_columns,
)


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
    restrictive: bool = False,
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
    if restrictive:
        parts.append(sql.SQL(" AS RESTRICTIVE"))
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
    from .roles import _DEFAULT_MANAGER_SCOPE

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


@dataclass(frozen=True)
class _RlsContext:
    sql: Any
    tbl: _TableEntry
    cols: list[str]
    api_cmds: set[str]
    api_tasks: tuple[str, ...]
    true_expr: Any


ExprBuilder = Callable[[_RlsContext], Any]


@dataclass(frozen=True)
class TableRlsSpec:
    """Declarative specification of `sw_api` per-command RLS policies for a table or template."""

    select_using: ExprBuilder | None = None
    insert_check: ExprBuilder | None = None
    update_using: ExprBuilder | None = None
    update_check: ExprBuilder | None = None
    delete_using: ExprBuilder | None = None
    filter_by_api_cmds: bool = False


def _views_expr_for_table(sql: Any, tbl: _TableEntry, cols: list[str]) -> Any:
    key = (tbl.schema, tbl.name)
    fixed = _VIEWS_RLS_EXPRS.get(key)
    if fixed is not None:
        if key == ("audit", "event") and "unchained_security" not in cols:  # a schema before 0063
            fixed = fixed.replace(" AND NOT unchained_security", "")
        return sql.SQL(fixed)
    if tbl.template == "owned":
        return _owned_read_expr(sql, tbl, cols)
    if tbl.template in ("config", "ops", "audit"):
        return sql.SQL("(SELECT ctx.kind()) IS NOT NULL")
    return sql.SQL("(SELECT ctx.is_admin())")


_VIEWS_RLS_EXPRS: dict[tuple[str, str], str] = {
    # F-076: non-security events to every verified context, security events at auditor level only
    ("audit", "event"): (
        "(NOT security AND NOT unchained_security AND (SELECT ctx.kind()) IS NOT NULL) "
        "OR (SELECT ctx.at_least('auditor', NULL))"
    ),
    ("audit", "chain_head"): "(SELECT ctx.at_least('auditor', NULL))",
    ("audit", "siem_target"): "(SELECT ctx.at_least('auditor', NULL))",
    ("audit", "prune_log"): "(SELECT ctx.at_least('auditor', NULL))",
    ("audit", "condition"): (
        "((NOT EXISTS (SELECT 1 FROM audit.kind k WHERE k.name = event_kind AND k.security)) "
        "AND (SELECT ctx.kind()) IS NOT NULL) "
        "OR (SELECT ctx.at_least('auditor', NULL))"
    ),
    ("ops", "note"): "(SELECT ctx.is_admin()) OR (SELECT ctx.task()) = 'status'",
    ("ops", "acme_account"): "(SELECT ctx.is_admin())",
}


def _api_session_sel_del(c: _RlsContext) -> Any:
    return _owned_read_expr(c.sql, c.tbl, c.cols) + c.sql.SQL(" OR ") + _task_in_expr(c.sql, c.api_tasks)


def _api_session_del(c: _RlsContext) -> Any:
    # a delete follows api.session_revoke's rule, never reading rights: the built-in administrator, the
    # account's own session, an account the caller may manage (enterprise.users RW and the subset rule), a task
    return (
        c.sql.SQL(
            "(SELECT ctx.is_builtin_admin()) OR user_id = (SELECT ctx.user_id()) "
            "OR ctx.may_manage(user_id, 'enterprise.users') OR "
        )
        + _task_in_expr(c.sql, c.api_tasks)
    )


def _api_sa_disable_expr(c: _RlsContext) -> Any:
    # the built-in administrator, or a caller whose role covers the key's (api.sa_disable checks it first)
    return (
        c.sql.SQL("(SELECT ctx.is_admin()) OR ctx.may_disable_service_account(service_account_id) OR ")
        + _task_in_expr(c.sql, c.api_tasks)
    )


def _api_revocation_write_expr(c: _RlsContext) -> Any:
    # as api.revocation_note: a signed-in user records the revocation of its own account's sessions
    return (
        c.sql.SQL(
            "(SELECT ctx.at_least('manager', 'enterprise.users')) OR "
            "((SELECT ctx.kind()) = 'user' AND subject = (SELECT ctx.user_id())) OR "
        )
        + _task_in_expr(c.sql, c.api_tasks)
    )


def _api_note_expr(c: _RlsContext) -> Any:
    return c.sql.SQL("(SELECT ctx.kind()) IS NOT NULL AND NOT (SELECT ctx.restricted())")


def _api_task_expr(c: _RlsContext) -> Any:
    return _task_in_expr(c.sql, c.api_tasks)


def _api_cap_expr(c: _RlsContext) -> Any:
    expr = _task_in_expr(c.sql, c.api_tasks)
    if (c.tbl.schema, c.tbl.name) == ("auth", "network_marker"):
        expr = expr + c.sql.SQL(" OR (SELECT ctx.is_admin())")
    return expr


def _api_owned_full_expr(c: _RlsContext) -> Any:
    owned_expr = _owned_read_expr(c.sql, c.tbl, c.cols)
    if c.api_tasks:
        return owned_expr + c.sql.SQL(" OR ") + _task_in_expr(c.sql, c.api_tasks)
    return owned_expr


def _api_owned_ins_expr(c: _RlsContext) -> Any:
    owner_col = c.tbl.owner_column or ("user_id" if "user_id" in c.cols else "id")
    if owner_col in c.cols:
        ins_base = c.sql.SQL("(SELECT ctx.is_admin()) OR {} = (SELECT ctx.user_id())").format(
            c.sql.Identifier(owner_col)
        )
    else:
        ins_base = c.sql.SQL("(SELECT ctx.is_admin())")
    if c.api_tasks:
        return ins_base + c.sql.SQL(" OR ") + _task_in_expr(c.sql, c.api_tasks)
    return ins_base


def _api_fallback_expr(c: _RlsContext) -> Any:
    return _task_in_expr(c.sql, c.api_tasks) if c.api_tasks else c.sql.SQL("(SELECT ctx.is_admin())")


_API_CONFIG_SPEC = TableRlsSpec(
    select_using=lambda c: c.true_expr,
    insert_check=lambda c: c.true_expr,
    update_using=lambda c: c.true_expr,
    update_check=lambda c: c.true_expr,
    delete_using=lambda c: c.true_expr,
    filter_by_api_cmds=True,
)

_API_CAPABILITY_SPEC = TableRlsSpec(
    select_using=_api_cap_expr,
    insert_check=_api_cap_expr,
    update_using=_api_cap_expr,
    update_check=_api_cap_expr,
    delete_using=_api_cap_expr,
    filter_by_api_cmds=False,
)

_API_OWNED_SPEC = TableRlsSpec(
    select_using=_api_owned_full_expr,
    insert_check=_api_owned_ins_expr,
    update_using=_api_owned_full_expr,
    update_check=_api_owned_full_expr,
    delete_using=_api_owned_full_expr,
    filter_by_api_cmds=True,
)

_API_FALLBACK_SPEC = TableRlsSpec(
    select_using=_api_fallback_expr,
    insert_check=_api_fallback_expr,
    update_using=_api_fallback_expr,
    update_check=_api_fallback_expr,
    delete_using=_api_fallback_expr,
    filter_by_api_cmds=True,
)

_API_RLS_SPECS: dict[tuple[str, str], TableRlsSpec] = {
    # Strictly INSERT only; ZERO SELECT on audit.event
    ("audit", "event"): TableRlsSpec(insert_check=lambda c: c.true_expr),
    ("audit", "chain_head"): _API_CONFIG_SPEC,
    ("audit", "spool_seen"): _API_CONFIG_SPEC,
    ("audit", "condition"): _API_CONFIG_SPEC,
    ("policy", "config_secret"): TableRlsSpec(
        select_using=lambda c: c.sql.SQL("(SELECT ctx.task()) = 'directory'"),
    ),
    ("identity", "credential"): TableRlsSpec(
        select_using=lambda c: _task_in_expr(c.sql, c.api_tasks or ("signin",)),
    ),
    ("auth", "session"): TableRlsSpec(
        select_using=_api_session_sel_del,
        update_using=lambda c: c.sql.SQL("id = (SELECT ctx.session_id()) AND user_id = (SELECT ctx.user_id())"),
        update_check=lambda c: c.sql.SQL("id = (SELECT ctx.session_id()) AND user_id = (SELECT ctx.user_id())"),
        delete_using=_api_session_del,
    ),
    ("identity", "service_account_disable"): TableRlsSpec(
        select_using=_api_sa_disable_expr,
        insert_check=_api_sa_disable_expr,
    ),
    ("identity", "service_account_use"): TableRlsSpec(
        select_using=_api_task_expr,
        insert_check=_api_task_expr,
    ),
    ("auth", "session_revocation"): TableRlsSpec(
        select_using=lambda c: c.true_expr,
        insert_check=_api_revocation_write_expr,
        update_using=_api_revocation_write_expr,
        update_check=_api_revocation_write_expr,
    ),
    ("ops", "note"): TableRlsSpec(
        select_using=_api_note_expr,
        insert_check=_api_note_expr,
        update_using=_api_note_expr,
        update_check=_api_note_expr,
    ),
    ("ops", "acme_account"): TableRlsSpec(
        select_using=_api_task_expr,
        insert_check=_api_task_expr,
        update_using=_api_task_expr,
        update_check=_api_task_expr,
    ),
    ("audit", "siem_target"): TableRlsSpec(
        select_using=_api_task_expr,
        insert_check=_api_task_expr,
        update_using=_api_task_expr,
        update_check=_api_task_expr,
    ),
}


def _resolve_api_rls_spec(tbl: _TableEntry) -> TableRlsSpec:
    key = (tbl.schema, tbl.name)
    if key in _API_RLS_SPECS:
        return _API_RLS_SPECS[key]
    if key in _API_CONFIG_READ_TABLES:
        return _API_CONFIG_SPEC
    if tbl.template == "capability":
        return _API_CAPABILITY_SPEC
    if tbl.template == "owned":
        return _API_OWNED_SPEC
    return _API_FALLBACK_SPEC


def _emit_api_rls_policies(
    cur: Any,
    ctx: _RlsContext,
    api_role: str,
    existing_pols: set[str],
    *,
    additive: bool,
) -> None:
    spec = _resolve_api_rls_spec(ctx.tbl)
    schema, table = ctx.tbl.schema, ctx.tbl.name
    cmds = ctx.api_cmds
    check_cmds = spec.filter_by_api_cmds

    if spec.select_using is not None and (not check_cmds or "SELECT" in cmds):
        _create_policy(
            cur, ctx.sql, schema, table, f"{table}_api_select",
            "SELECT", [api_role], spec.select_using(ctx), None,
            existing=existing_pols, additive=additive,
        )
    if spec.insert_check is not None and (not check_cmds or "INSERT" in cmds):
        _create_policy(
            cur, ctx.sql, schema, table, f"{table}_api_insert",
            "INSERT", [api_role], None, spec.insert_check(ctx),
            existing=existing_pols, additive=additive,
        )
    if spec.update_using is not None and (not check_cmds or "UPDATE" in cmds):
        u_chk = spec.update_check(ctx) if spec.update_check is not None else None
        _create_policy(
            cur, ctx.sql, schema, table, f"{table}_api_update",
            "UPDATE", [api_role], spec.update_using(ctx), u_chk,
            existing=existing_pols, additive=additive,
        )
    if spec.delete_using is not None and (not check_cmds or "DELETE" in cmds):
        _create_policy(
            cur, ctx.sql, schema, table, f"{table}_api_delete",
            "DELETE", [api_role], spec.delete_using(ctx), None,
            existing=existing_pols, additive=additive,
        )


def _render_owner_and_explicit_policies(
    cur: Any,
    sql: Any,
    tbl: _TableEntry,
    roles: dict[str, str],
    true_expr: Any,
    existing_pols: set[str],
    *,
    additive: bool,
) -> None:
    schema, table = tbl.schema, tbl.name
    _create_policy(
        cur, sql, schema, table, f"{table}_owner",
        None, [roles["owner"]], true_expr, true_expr,
        existing=existing_pols, additive=additive,
    )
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
            cur, sql, schema, table, pol.name,
            pol.command.upper() if pol.command else None,
            pol_roles, u_expr, c_expr,
            existing=existing_pols, additive=additive, restrictive=pol.restrictive,
        )


def _render_backup_and_self_check_policies(
    cur: Any,
    sql: Any,
    manifest: _Manifest,
    tbl: _TableEntry,
    roles: dict[str, str],
    schema_usage: dict[str, set[str]],
    true_expr: Any,
    existing_pols: set[str],
    *,
    additive: bool,
) -> None:
    schema, table = tbl.schema, tbl.name
    key = (schema, table)
    backup_role = roles["backup"]
    login_roles = _present_roles(_LOGIN_KEYS, roles)

    # Never grant backup SELECT on backup="none" tables (e.g. ctx.key or restore_state.restore_pending)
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


def _render_definer_policies(
    cur: Any,
    sql: Any,
    tbl: _TableEntry,
    roles: dict[str, str],
    schema_usage: dict[str, set[str]],
    true_expr: Any,
    existing_pols: set[str],
    *,
    additive: bool,
) -> None:
    schema, table = tbl.schema, tbl.name
    key = (schema, table)
    ctx_role = roles["ctx"]
    mint_role = roles["mint"]

    # sw_ctx grants & policies
    ctx_definers = [d for d in tbl.definers if _normalize_role_key(d.role) == "ctx"]
    if ctx_definers:
        for d in ctx_definers:
            for op in d.ops:
                _grant_table_cmd(cur, sql, schema, table, ctx_role, op)
                schema_usage.setdefault(schema, set()).add(ctx_role)
                if op.cmd.upper() == "SELECT":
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

    # sw_mint grants & policies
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


def _render_direct_access_policies(
    cur: Any,
    sql: Any,
    tbl: _TableEntry,
    roles: dict[str, str],
    schema_usage: dict[str, set[str]],
    true_expr: Any,
    existing_pols: set[str],
    *,
    additive: bool,
) -> None:
    schema, table = tbl.schema, tbl.name
    # Hard invariant: ctx.key holds the HMAC key and is NEVER directly readable or writable.
    if (schema, table) == ("ctx", "key"):
        return

    owner_role = roles["owner"]
    helper_r = roles["helper_r"]
    helper_w = roles["helper_w"]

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
        # UPDATE/DELETE WHERE and RETURNING require SELECT privilege on the table: the manifest declares it
        if cmds_present & {"INSERT", "UPDATE", "DELETE"} and "SELECT" not in cmds_present:
            if rname not in direct_read_roles:
                raise RoleCheckError(f"manifest: {rname} writes {schema}.{table} and declares no select on it")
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
    owner_role = roles["owner"]
    views_role = roles["views"]
    api_role = roles["api"]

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
            r for r in _present_roles((*_DEFINER_KEYS, *_PROCESS_KEYS), roles) if r != owner_role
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

    _render_owner_and_explicit_policies(
        cur, sql, tbl, roles, true_expr, existing_pols, additive=additive,
    )
    _render_backup_and_self_check_policies(
        cur, sql, manifest, tbl, roles, schema_usage, true_expr, existing_pols, additive=additive,
    )
    _render_definer_policies(
        cur, sql, tbl, roles, schema_usage, true_expr, existing_pols, additive=additive,
    )
    _render_direct_access_policies(
        cur, sql, tbl, roles, schema_usage, true_expr, existing_pols, additive=additive,
    )

    # sw_views SELECT grant & policy (for any table with view readers)
    if any(rd.access == "views" and rd.levels for rd in tbl.reads):
        cur.execute(
            sql.SQL("GRANT SELECT ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(views_role)
            )
        )
        schema_usage.setdefault(schema, set()).add(views_role)
        views_expr = _views_expr_for_table(sql, tbl, cols)
        _create_policy(
            cur, sql, schema, table, f"{table}_views_select",
            "SELECT", [views_role], views_expr, None,
            existing=existing_pols, additive=additive,
        )

    # sw_api grants & separate single-command policies
    api_ops, api_tasks = _api_spec_from_manifest(tbl)
    api_cmds = {op.cmd.upper() for op in api_ops}
    if api_ops:
        for op in api_ops:
            _grant_table_cmd(cur, sql, schema, table, api_role, op)
        schema_usage.setdefault(schema, set()).add(api_role)
        rls_ctx = _RlsContext(
            sql=sql,
            tbl=tbl,
            cols=cols,
            api_cmds=api_cmds,
            api_tasks=api_tasks,
            true_expr=true_expr,
        )
        _emit_api_rls_policies(cur, rls_ctx, api_role, existing_pols, additive=additive)


_CREATE_POLICY_RE = re.compile(r'^CREATE POLICY ("(?:[^"]|"")+"|[a-z_][a-z0-9_]*) ON ')


class _PolicyRecorder:
    """A cursor stand-in for check_rls_gate: _render_table_grants_and_rls runs against it to name the policies it would
    create, each with its CREATE POLICY statement, and the GRANTs it would run. Catalogue reads (plain SELECT text) go
    to the real cursor; every other statement is recorded, never run."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur
        self.policy_names: set[str] = set()
        self.statements: dict[str, str] = {}
        self.grants: list[str] = []  # each GRANT statement, for privilege_matrix

    def execute(self, query: Any, params: Any = None) -> None:
        if isinstance(query, str):
            if query.lstrip().upper().startswith("SELECT"):
                self._cur.execute(query, params)
            return
        text = query.as_string(self._cur)
        if text.startswith("GRANT "):
            self.grants.append(text)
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
) -> _PolicyRecorder:
    """What apply_manifest (non-additive) runs on `tbl`: its policies (`statements`, name -> CREATE POLICY statement)
    and its GRANTs."""
    rec = _PolicyRecorder(cur)
    _render_table_grants_and_rls(rec, sql, manifest, tbl, cols, roles, {}, additive=False)
    return rec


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


def check_rls_gate(conn: Any, *, policy_text_noted: bool = False) -> None:
    """Enforce the end-of-migrate RLS, manifest, partition ACL, and view barrier gate (§3.5).

    Raises ``RoleCheckError`` on any violation so the migration transaction rolls back.
    ``policy_text_noted`` is True when the render's note says every policy still reads as it did after the last full
    render, which passed this gate: check 5 then compares the names only. Its comparison of a policy's text creates the
    policy anew, which locks the table against reads.
    """
    manifest = _load_manifest()
    violations: list[str] = []

    from .. import refused, remote

    with conn.cursor() as cur:
        roles = _resolve_roles(cur, manifest)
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

        rendered: dict[tuple[str, str], list[str]] = {}  # each table's GRANTs, so check 8 does not render it again
        for key, tbl in manifest.tables.items():
            if key not in base_tables_now:
                continue
            rec = _expected_policies(cur, sql, manifest, tbl, _table_columns(cur, key[0], key[1]), roles)
            expected, rendered[key] = rec.statements, rec.grants
            actual = _existing_policies(cur, key[0], key[1])
            for name in sorted(set(expected) - actual):
                violations.append(f"missing RLS policy {name} on {key[0]}.{key[1]}")
            for name in sorted(actual - set(expected)):
                violations.append(f"unexpected RLS policy {name} on {key[0]}.{key[1]}")
            for name in sorted(actual & set(expected)) if not policy_text_noted else ():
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
        login_roles = sorted(set(_present_roles(_LOGIN_KEYS, roles)))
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

        # a login role's own right or membership is the cause of what else is found for it: it alone is told
        refusal = refused.login_role_refused(cur, roles)
        if refusal is not None:
            raise refusal

    # 8. Table and column rights, table owners and role flags are what the manifest renders
    from .privilege_matrix import privilege_mismatches  # it renders with this module
    violations.extend(privilege_mismatches(conn, rendered=rendered))

    if violations:
        raise RoleCheckError("RLS gate failed: " + "; ".join(violations))
