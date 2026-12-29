"""PostgreSQL table, view, function, schema-USAGE, vacuum, and partition grant rendering."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .manifests import _Manifest, _OpSpec, _TableEntry, _effective_backup, _load_manifest, _normalize_role_key
from .roles import (
    _BUILTIN_FUNCTION_GRANTS,
    _CHURN_FILLFACTOR,
    _DEFAULT_MANAGER_SCOPE,
    _DEFINER_KEYS,
    _INTERNAL_CTX_FUNCS,
    _LOGIN_KEYS,
    _PROCESS_KEYS,
    _READ_ONLY_KEYS,
    _VIEW_SCHEMAS,
    _existing_base_tables,
    _existing_pg_roles,
    _expand_role_token,
    _present_roles,
    _resolve_roles,
)

# Each event view has a companion with the same rows and readers, ordered newest first: a newest-first page
# (ORDER BY id DESC LIMIT n) reads it and walks the partitions' id indexes backwards instead of sorting the trail.
EVENT_NEWEST_VIEW = "event_newest"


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
            if "unchained_security" not in cols:  # a schema before 0063
                return sql.SQL("NOT security")
            return sql.SQL("NOT security AND NOT unchained_security")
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

    scoped_projections = {
        fn.name for fn in manifest.functions if fn.schema == "v_self" and fn.name.startswith("read_")
    }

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

            projection = "read_" + v_name
            scoped = tbl.schema == "production" and v_schema == "v_self" and projection in scoped_projections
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

                    if scoped:
                        cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(v_schema, projection)))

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
                select_columns = [sql.Identifier(c) for c in vis_cols]
                if (tbl.schema, tbl.name) == ("production", "private_event"):
                    # Number only rows surviving the sealed scope and epoch predicates.
                    select_columns[vis_cols.index("stream_sequence")] = sql.SQL(
                        "row_number() OVER (PARTITION BY event_epoch ORDER BY stream_sequence) AS stream_sequence"
                    )
                select_query = sql.SQL("SELECT {} FROM {}.{} WHERE {}{}").format(
                    sql.SQL(", ").join(select_columns), sql.Identifier(tbl.schema), sql.Identifier(tbl.name),
                    where_expr, tail,
                )
                if scoped:
                    # Run this exact public projection under the existing non-login view owner.
                    # Readers can execute it directly with precisely the same columns and sealed scope.
                    cur.execute(
                        "SELECT a.attname, pg_catalog.format_type(a.atttypid,a.atttypmod) "
                        "FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                        "WHERE n.nspname=%s AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped",
                        (tbl.schema, tbl.name),
                    )
                    types = dict(cur.fetchall())
                    returns = sql.SQL(", ").join(
                        sql.SQL("{} {}").format(sql.Identifier(col), sql.SQL(types[col])) for col in vis_cols
                    )
                    function = sql.Identifier(v_schema, projection)
                    cur.execute(sql.SQL(
                        "CREATE OR REPLACE FUNCTION {}() RETURNS TABLE ({}) LANGUAGE sql STABLE SECURITY DEFINER "
                        "SET search_path=pg_catalog,pg_temp AS {}"
                    ).format(function, returns, sql.Literal(select_query.as_string(cur))))
                    cur.execute(sql.SQL("REVOKE ALL ON FUNCTION {}() FROM PUBLIC").format(function))
                    # Initial installation renders function grants before creating these projections.
                    cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {}() TO {}").format(
                        function, sql.SQL(", ").join(map(sql.Identifier, readers)),
                    ))
                    select_query = sql.SQL("SELECT {} FROM {}()").format(
                        sql.SQL(", ").join(map(sql.Identifier, vis_cols)), function,
                    )
                cur.execute(
                    sql.SQL("CREATE OR REPLACE VIEW {}.{} WITH (security_barrier = true) AS {}").format(
                        sql.Identifier(v_schema), sql.Identifier(v_name), select_query,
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

    # Hard security invariants: internal ctx functions are NEVER granted externally,
    # and read-only process roles NEVER receive EXECUTE on api.* mutators.
    for internal_key in _INTERNAL_CTX_FUNCS:
        desired[internal_key] = set()
    for (f_schema, _f_name), rkeys in list(desired.items()):
        if f_schema == "api":
            rkeys.difference_update(_READ_ONLY_KEYS)

    owner_role = roles["owner"]
    all_managed_roles = [r for r in _present_roles((*_DEFINER_KEYS, *_PROCESS_KEYS), roles) if r in existing_roles]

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

    # Always ensure every login role has USAGE on restore_state and ops
    for sname in ("restore_state", "ops"):
        if sname in existing_schemas:
            schema_usage.setdefault(sname, set()).update(_present_roles(_LOGIN_KEYS, roles))

    # Always ensure sw_ctx has USAGE on ctx/auth/policy/identity/ops, and sw_api on api
    for sname in ("ctx", "auth", "policy", "identity", "ops"):
        if sname in existing_schemas:
            schema_usage.setdefault(sname, set()).add(roles["ctx"])
    if "api" in existing_schemas:
        schema_usage.setdefault("api", set()).add(roles["api"])

    # Never grant read-only roles USAGE on api
    if "api" in schema_usage:
        schema_usage["api"].difference_update(_present_roles(_READ_ONLY_KEYS, roles))

    managed_schemas = sorted(
        (set(manifest.schemas) | set(_VIEW_SCHEMAS.values()) | {"restore_state", "ctx", "api"})
        & existing_schemas
    )
    non_owner_roles = [
        r for r in _present_roles((*_DEFINER_KEYS, *_PROCESS_KEYS), roles)
        if r != owner_role and r in existing_roles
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
        r for r in _present_roles((*_DEFINER_KEYS, *_PROCESS_KEYS), roles)
        if r not in (owner_role, backup_role) and r in existing_roles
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


def ensure_partitions(conn: Any) -> None:
    """Create monthly partitions (current + 3 months ahead) and enforce strict partition ACLs."""
    from psycopg import sql

    manifest = _load_manifest()
    with conn.cursor() as cur:
        roles = _resolve_roles(cur, manifest)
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
