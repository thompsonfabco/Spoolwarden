"""RBAC roles, active sessions, and service account routes for Setup Console Enterprise."""
from __future__ import annotations

import re

import anyio
from starlette.requests import Request

from ... import demo
from ...enterprise import rbac, sessions
from .context import (
    EnterpriseRouteCtx,
    _effective_candidate_perms,
    _int_field,
    _rbac_schema,
    _str_field,
    _valid_id,
    _valid_perm_map,
)
from .routes_users import _check_target_user_subset


async def roles_list(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    schema = _rbac_schema()
    if demo.is_on():
        return {"roles": [], "builtin_roles": schema["builtin_roles"], "sections": schema["sections"]}
    r = await ctx.page._helper({"op": "enterprise_role_op", "action": "list"})
    return {
        "roles": r.get("roles", []),
        "builtin_roles": schema["builtin_roles"],
        "sections": schema["sections"],
    }


async def roles_upsert(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    name = _str_field(body, "name", required=True, max_len=64)
    role_id = _str_field(body, "id", max_len=64) or _str_field(body, "role_id", max_len=64)
    if not role_id:
        role_id = re.sub(r"[^a-z0-9_-]+", "_", name.lower()).strip("_-")[:64]
        if not role_id:
            raise Refused(400, "id or name is required", field="id")
    if role_id in rbac.BUILTIN_ROLES or role_id in rbac.DEVICE_ROLES:
        raise Refused(400, f"built-in role {role_id!r} cannot be changed; make a custom role instead", field="id")
    sections = _valid_perm_map(body.get("sections"), "sections")
    if sections is None:
        raise Refused(400, "sections must map section ids to NA, RO, or RW", field="sections")
    raw_fns = body.get("functions") if "functions" in body else body.get("overrides")
    functions = _valid_perm_map(raw_fns, "functions")
    existing = await anyio.to_thread.run_sync(rbac.get_role, role_id)
    action = "update" if existing is not None else "create"
    merged_sections = (
        {**dict(existing.get("sections") or {}), **sections}
        if action == "update" and existing is not None
        else sections
    )
    merged_functions = (
        dict(existing.get("functions") or {})
        if action == "update" and existing is not None and raw_fns is None
        else (functions or {})
    )
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        if existing is not None:
            if not await anyio.to_thread.run_sync(rbac.is_subset_of, existing["id"], caller.get("role", "")):
                raise Refused(403, "cannot modify a role with higher permissions than your own")
        cand_perms = _effective_candidate_perms(merged_sections, merged_functions)
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, cand_perms, caller.get("role", "")):
            raise Refused(403, "cannot grant permissions exceeding your own role")
    baseline = body.get("baseline")
    if action == "update" or "baseline" in body:
        if action != "update" or not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{64}", baseline):
            raise Refused(409, "Role changed. Reload roles and review the changes before saving.")
    r = await ctx.page._helper({
        "op": "enterprise_role_op",
        "action": action,
        **({"baseline": baseline} if action == "update" else {}),
        "code": body.get("code", ""),
        "id": role_id,
        "name": name,
        "sections": merged_sections,
        "functions": merged_functions,
    })
    ctx.emit("enterprise.role_changed", {"type": "hub", "id": role_id}, {"role": role_id, "action": action})
    ctx.page.audit(request, f"enterprise role {name} saved")
    return {"ok": True, "role": r.get("role")}


async def roles_delete(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    rid = _valid_id(request.path_params.get("role_id", ""), "role_id")
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        existing = await anyio.to_thread.run_sync(rbac.get_role, rid)
        if existing is not None and not await anyio.to_thread.run_sync(
            rbac.is_subset_of, existing["id"], caller.get("role", "")
        ):
            raise Refused(403, "cannot delete a role with higher permissions than your own")
        if existing is not None and caller.get("role") != "administrator" and existing["id"] == "administrator":
            raise Refused(403, "only an administrator may delete an administrator-class role")
    await ctx.page._helper({
        "op": "enterprise_role_op",
        "action": "delete",
        "code": body.get("code", ""),
        "id": rid,
    })
    ctx.emit("enterprise.role_changed", {"type": "hub", "id": rid}, {"role": rid, "action": "deleted"})
    ctx.page.audit(request, f"enterprise role {rid} deleted")
    return {"ok": True}


async def sessions_list(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    if demo.is_on():
        return {"sessions": []}
    # the code's grant transaction (service role under the setup-code context), or for a signed-in caller the
    # service role under its own session (RLS): never the helper's role
    tok = sessions.session_token(request.cookies) or ""
    try:
        sess_list = await ctx.page.code_tx(
            request, lambda tx: sessions.list_sessions(tx=tx, session_token=tok), write=False
        )
    except Exception as exc:
        from ...enterprise.store import break_glass
        from ...setup_page import _db_unavailable_banner, _is_store_unavailable
        if break_glass.is_active() and (
            _is_store_unavailable(exc) or (isinstance(exc, Refused) and exc.status == 401)
        ):
            from ... import database_ask
            raise Refused(503, _db_unavailable_banner(exc), code="ent_db_unavailable",
                          **({"reason": "database_unreachable"} if database_ask.unanswered(exc) else {})) from exc
        raise
    return {"sessions": sess_list}


async def sessions_revoke(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    demo.stop()
    sid = _valid_id(request.path_params.get("session_id", ""), "session_id")
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        tok = sessions.session_token(request.cookies) or ""
        all_sess = await anyio.to_thread.run_sync(lambda: sessions.list_sessions(session_token=tok))
        target_sess = next((s for s in all_sess if s.get("id") == sid), None)
        if target_sess is not None and target_sess.get("user_id"):
            await _check_target_user_subset(ctx, request, target_sess["user_id"])
    await ctx.page.code_grant(request)              # checked before the helper changes anything
    # one helper op, one transaction: the root seal (F-002), the session and its event
    await ctx.page._helper({"op": "session_seals_drop", "session_ids": [sid], "code": body.get("code", "")})
    ctx.page.audit(request, f"enterprise session {sid} revoked")
    return {"ok": True}


async def sessions_revoke_all(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "only administrators may revoke all sessions")
    # seals (F-002) and sessions together, in the helper: deleting every session is the helper role's
    r = await ctx.page._helper({"op": "enterprise_sessions_revoke_all", "code": body.get("code", "")})
    count = int(r.get("revoked") or 0)
    ctx.emit(
        "enterprise.session_revoked",
        {"type": "hub", "id": "all"},
        {"target": "all", "session_id": "all", "reason": "admin_revoke_all"},
    )
    ctx.page.audit(request, f"all enterprise sessions revoked ({count})")
    return {"ok": True, "revoked": count}


async def service_accounts_list(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    if demo.is_on():
        return {"service_accounts": []}
    r = await ctx.page._helper({"op": "enterprise_service_account_op", "action": "list"})
    return {"service_accounts": r.get("service_accounts", [])}


async def service_accounts_create(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    name = _str_field(body, "name", required=True, max_len=128)
    role = _str_field(body, "role", max_len=64) or "viewer"
    expires_days = _int_field(
        body.get("expires_in_days") if "expires_in_days" in body else body.get("expires_days"),
        "expires_in_days",
        minimum=1,
    )
    raw_cidrs = body.get("allowed_cidrs") if "allowed_cidrs" in body else body.get("cidr_allowlist")
    if raw_cidrs is not None and (not isinstance(raw_cidrs, list) or not all(isinstance(x, str) for x in raw_cidrs)):
        raise Refused(400, "allowed_cidrs must be a list of IP/CIDR strings", field="allowed_cidrs")
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, role, caller.get("role", "")):
            raise Refused(403, "cannot assign a role with higher permissions than your own")
        if caller.get("role") != "administrator" and role == "administrator":
            raise Refused(403, "only an administrator may give a service account an administrator-class role")
    req: dict = {
        "op": "enterprise_service_account_op",
        "action": "create",
        "code": body.get("code", ""),
        "name": name,
        "role": role,
        "created_by": caller.get("username", "") if caller else "",
        "owner_id": caller.get("id", "") if caller else "",
    }
    if expires_days is not None:
        req["expires_in_days"] = expires_days
    if raw_cidrs is not None:
        req["allowed_cidrs"] = raw_cidrs
    r = await ctx.page._helper(req)                 # the helper wrote the key and its event in one transaction
    ctx.page.audit(request, f"service account {name} created")
    return {"ok": True, **r}


async def service_accounts_revoke(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    sa_id = _valid_id(request.path_params.get("sa_id", ""), "sa_id")
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        from ...enterprise import service_accounts
        tok = sessions.session_token(request.cookies) or ""
        all_sa = await anyio.to_thread.run_sync(lambda: service_accounts.list_service_accounts(session_token=tok))
        target_sa = next((s for s in all_sa if s.get("id") == sa_id), None)
        # not visible to this session (RLS; an owner-less key): the helper's subset rule decides
        if target_sa is not None and not await anyio.to_thread.run_sync(
            rbac.is_subset_of, target_sa.get("role", ""), caller.get("role", "")
        ):
            raise Refused(403, "cannot revoke a service account with higher permissions than your own")
    await ctx.page._helper({
        "op": "enterprise_service_account_op",
        "action": "revoke",
        "code": body.get("code", ""),
        "sa_id": sa_id,
    })                                          # the helper revoked the key and wrote its event
    ctx.page.audit(request, f"service account {sa_id} revoked")
    return {"ok": True}


ROUTE_SPECS = (
    ("/enterprise/roles", roles_list, "GET", False),
    ("/enterprise/roles", roles_upsert, "POST", True),
    ("/enterprise/roles/{role_id}/delete", roles_delete, "POST", True),
    ("/enterprise/sessions", sessions_list, "GET", False),
    ("/enterprise/sessions/revoke-all", sessions_revoke_all, "POST", True),
    ("/enterprise/sessions/{session_id}/revoke", sessions_revoke, "POST", True),
    ("/enterprise/service-accounts", service_accounts_list, "GET", False),
    ("/enterprise/service-accounts", service_accounts_create, "POST", True),
    ("/enterprise/service-accounts/{sa_id}/revoke", service_accounts_revoke, "POST", True),
)
