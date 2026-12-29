"""Local/external user CRUD and SCIM v2 routes for Setup Console Enterprise."""
from __future__ import annotations

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ... import datastore_mode, demo, http_body
from ...enterprise import policy, rbac, sessions, users
from .context import (
    EnterpriseRouteCtx,
    _bool_field,
    _int_field,
    _str_field,
    _valid_id,
)


async def _check_target_user_subset(ctx: EnterpriseRouteCtx, request: Request, uid: str) -> None:
    from ...setup_page import Refused
    caller = getattr(request.state, "enterprise_user", None)
    if caller is None:
        return
    # the kit server reads the target through the caller's own session (RLS), never the helper's role
    tok = sessions.session_token(request.cookies) or ""
    target = await anyio.to_thread.run_sync(lambda: users.get_user(uid, session_token=tok))
    if target is None:
        # not visible to this session (RLS: an AAL-1 administrator sees only itself): the helper decides, with
        # its own subset rule, when the change reaches it
        return
    if not await anyio.to_thread.run_sync(rbac.is_subset_of, target.get("role", ""), caller.get("role", "")):
        raise Refused(403, "cannot modify a user with higher permissions than your own")
    # the helper's rule (ctx.may_manage): an account holding the built-in administrator role is the built-in
    # administrator's; any other account whose role is a subset of the caller's may be managed
    if caller.get("role") != "administrator" and (target.get("role") or "").strip().lower() == "administrator":
        raise Refused(403, "only the built-in administrator may manage an account holding the administrator role")


async def users_list(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    if demo.is_on():
        return {"users": []}
    r = await ctx.page._helper({"op": "enterprise_user_op", "action": "list"})
    return {"users": r.get("users", [])}


async def users_create(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    username = _str_field(body, "username", required=True, max_len=64)
    display_name = _str_field(body, "display_name", max_len=128)
    role = _str_field(body, "role", max_len=64)
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None:
        target_role = role or "viewer"
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, target_role, caller.get("role", "")):
            raise Refused(403, "cannot assign a role with higher permissions than your own")
        if caller.get("role") != "administrator" and target_role == "administrator":
            raise Refused(403, "only an administrator may assign an administrator-class role")
    email = _str_field(body, "email", max_len=256)
    active = _bool_field(body, "active")
    if active is None:
        active = _bool_field(body, "enabled")
    password = _str_field(body, "password", max_len=256)
    r = await ctx.page._helper({
        "op": "enterprise_user_op",
        "action": "create",
        "code": body.get("code", ""),
        "username": username,
        "display_name": display_name,
        "role": role,
        "email": email,
        "active": True if active is None else active,
        "password": password,
    })
    # the helper op wrote the account and its event in one transaction
    ctx.page.audit(request, f"enterprise user {username} created")
    return {"ok": True, "user": r.get("user")}


async def users_update(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    display_name = _str_field(body, "display_name", max_len=128)
    role = _str_field(body, "role", max_len=64)
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and role is not None:
        if not await anyio.to_thread.run_sync(rbac.is_subset_of, role, caller.get("role", "")):
            raise Refused(403, "cannot assign a role with higher permissions than your own")
        if caller.get("role") != "administrator" and role == "administrator":
            raise Refused(403, "only an administrator may assign an administrator-class role")
    email = _str_field(body, "email", max_len=256)
    active = _bool_field(body, "active")
    if active is None:
        active = _bool_field(body, "enabled")
    if active is False or role is not None:
        await ctx.page.code_grant(request)          # checked before the helper changes anything
    r = await ctx.page._helper({
        "op": "enterprise_user_op",
        "action": "update",
        "code": body.get("code", ""),
        "user_id": uid,
        "display_name": display_name,
        "role": role,
        "email": email,
        "active": active,
    })
    # the helper op revoked the account's sessions (disabled or role changed) and wrote the event in its one
    # transaction
    ctx.page.audit(request, f"enterprise user {uid} updated")
    return {"ok": True, "user": r.get("user")}


async def users_password(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    demo.stop()
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    password = _str_field(body, "password", required=True, max_len=256)
    await ctx.page.code_grant(request)              # checked before the helper changes anything
    await ctx.page._helper({
        "op": "enterprise_user_op",
        "action": "set_password",
        "code": body.get("code", ""),
        "user_id": uid,
        "password": password,
    })
    # one helper op, one transaction: the password set, the account unlocked (attempts, markers, delays), its
    # sessions revoked and one event; refused before any of it when the caller may not manage the account
    ctx.page.audit(request, f"enterprise user {uid} password changed")
    return {"ok": True}


async def users_delete(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    demo.stop()
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    await ctx.page.code_grant(request)              # checked before the helper changes anything
    await ctx.page._helper({
        "op": "enterprise_user_op",
        "action": "delete",
        "code": body.get("code", ""),
        "user_id": uid,
    })
    # the helper op revoked the account's sessions, deleted it and wrote the event in one transaction
    ctx.page.audit(request, f"enterprise user {uid} deleted")
    return {"ok": True}


async def users_reset_mfa(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    demo.stop()
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    await ctx.page.code_grant(request)              # checked before the helper changes anything
    # one helper op, one transaction: the factors cleared, the account unlocked, its sessions revoked, one event
    r = await ctx.page._helper({"op": "enterprise_mfa_reset", "code": body.get("code", ""), "user_id": uid})
    tok = sessions.session_token(request.cookies) or ""
    pub_user = r.get("user") or await ctx.page.code_tx(
        request, lambda tx: users.get_user(uid, tx=tx, session_token=tok), write=False
    )
    ctx.page.audit(request, f"enterprise user {uid} MFA reset")
    return {"ok": True, "user": pub_user}


async def users_mfa_enrol_code(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    """Issue a local account's single-use MFA enrolment code (shown once; only its hash is kept)."""
    from ...setup_page import Refused
    demo.stop()
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    r = await ctx.page._helper({"op": "enterprise_enrol_code_issue", "code": body.get("code", ""), "user_id": uid})
    code = r.get("enrol_code")
    expires_at = r.get("expires_at")
    ttl_s = int(r.get("ttl_s") or 900)
    if not code:
        raise Refused(503, "enrolment code could not be issued")
    ctx.page.audit(request, f"enterprise user {uid} MFA enrolment code issued")      # the helper wrote the event
    exp_val = int(expires_at) if isinstance(expires_at, (int, float)) else expires_at
    return {"ok": True, "enrol_code": code, "expires_at": exp_val, "ttl_s": ttl_s}


async def users_credentials(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    """Return active credential metadata (without public keys or secrets) for a managed user."""
    if demo.is_on():
        return {"credentials": []}
    uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
    await _check_target_user_subset(ctx, request, uid)
    r = await ctx.page._helper({"op": "enterprise_user_op", "action": "list_credentials", "user_id": uid})
    return {"credentials": r.get("credentials", [])}


_SCIM_ACTOR = {"type": "service", "id": "scim", "name": "SCIM"}
_SCIM_MAX_COUNT = 200       # SCIM maxResults: a page that fits the helper's reply


class _ScimHelper:
    """The SCIM bearer token's requests, sent to the root helper (`enterprise_scim_op`): the token hash and the
    account rows are the helper role's (design 4.2), never read or written by the kit server itself."""

    def __init__(self, auth: str, client: str = "") -> None:
        self.auth = auth
        self.client = client

    def ask(self, action: str, **fields) -> dict:
        import json
        from ...enterprise.auth import helper_client
        from ...helper import MAX_REQUEST
        req = {"op": "enterprise_scim_op", "auth": self.auth, "action": action, **fields}
        if self.client:
            req["client"] = self.client     # the address the helper records with the change it makes
        if len(json.dumps(req)) + 64 > MAX_REQUEST:     # helper_client encodes it the same way (ASCII escapes)
            raise helper_client.HelperRefused(413, "request too large")
        return helper_client.call("enterprise_scim_op", {k: v for k, v in req.items() if k != "op"})


def _scim_too_large() -> JSONResponse:
    return JSONResponse({"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                         "detail": "request too large", "status": "413"}, 413)


@datastore_mode.one_settings_reading
async def _scim_gate(ctx: EnterpriseRouteCtx, request: Request):
    from ...enterprise.auth.helper_client import HelperRefused
    from ...setup_page import BAD_HOST, HOME_ONLY, _store_error_json, trusted_proxy_nets
    from ...setup_page.proxy import auth_settings, sign_in_gate
    page = ctx.page
    try:
        await anyio.to_thread.run_sync(trusted_proxy_nets)         # any reread off the event loop
        if not await anyio.to_thread.run_sync(page._lan, request):
            return JSONResponse({"detail": HOME_ONLY}, 403)
        if not await anyio.to_thread.run_sync(page._host_ok, request):
            return JSONResponse({"detail": BAD_HOST}, 403)
        ent_on, _damaged = await anyio.to_thread.run_sync(sign_in_gate)
        if not ent_on:
            return JSONResponse({"error": "enterprise_disabled"}, 404)
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
        if allowlist and not await anyio.to_thread.run_sync(page._admin_ip_allowed, request, allowlist):
            return JSONResponse({"detail": "admin_ip_denied"}, 403)
        if not (pol.get("toggles") or {}).get("scim_enabled"):
            return JSONResponse({"detail": "SCIM is disabled"}, 404)
        helper = _ScimHelper(request.headers.get("authorization", ""), page._client_key(request))
        try:
            await anyio.to_thread.run_sync(lambda: helper.ask("auth"))
        except HelperRefused as e:
            if e.status == 403:
                return JSONResponse({"detail": "SCIM is disabled"}, 404)
            if e.status != 401:
                raise
            limited = await anyio.to_thread.run_sync(ctx.check_rate_limit, request, "scim_fail")
            if limited is not None:
                return limited
            ctx.emit(
                "auth.denied",
                {"type": "hub", "id": request.url.path},
                {"method": request.method, "path": request.url.path, "ip": page._client_key(request)},
                actor=_SCIM_ACTOR,
            )
            page.audit(request, "SCIM authentication failed")
            return JSONResponse({"detail": "Unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"})
        await anyio.to_thread.run_sync(auth_settings)      # the token checked out: damaged settings refuse here
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            demo.stop()     # only after the token checked out: an unauthenticated request never ends a demo
        return helper
    except Exception as exc:  # noqa: BLE001
        mapped = _store_error_json(exc)
        if mapped is not None:
            return mapped
        raise


async def scim_users(ctx: EnterpriseRouteCtx, request: Request):
    from ...enterprise.auth.helper_client import HelperRefused
    from ...setup_page import MAX_BODY, Refused, _store_error_json
    gate = await _scim_gate(ctx, request)
    if isinstance(gate, JSONResponse):
        return gate
    helper = gate
    try:
        if request.method == "GET":
            q = request.query_params
            start = _int_field(q.get("startIndex"), "startIndex", minimum=1) or 1
            count = min(_int_field(q.get("count"), "count", minimum=1) or 100, _SCIM_MAX_COUNT)
            flt = q.get("filter")
            fields = {"start_index": start, "count": count, **({"filter": flt} if flt is not None else {})}
            try:
                r = await anyio.to_thread.run_sync(lambda: helper.ask("list", **fields))
            except HelperRefused as e:
                if e.status == 413:
                    return _scim_too_large()
                if e.status != 400:
                    raise
                return JSONResponse(
                    {
                        "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
                        "scimType": "invalidFilter",
                        "detail": e.error,
                        "status": "400",
                    },
                    400,
                )
            return JSONResponse(r.get("result") or {}, status_code=200)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
        except http_body.BodyTooLarge:
            return JSONResponse({"detail": http_body.too_large_text()}, 413)
        except http_body.BadBody as e:
            return JSONResponse({"detail": str(e)}, 400)
        demo.stop()
        try:
            r = await anyio.to_thread.run_sync(lambda: helper.ask("create", payload=body))
        except HelperRefused as e:
            if e.status == 413:
                return _scim_too_large()
            if e.status != 400:
                raise
            return JSONResponse({"detail": e.error}, 400)
        created = r.get("user") or {}
        target = str(created.get("userName") or created.get("id") or "")
        # enterprise.user_changed is the helper's, written with the change (scim._audit_change)
        ctx.page.audit(request, f"SCIM created user {target}")
        return JSONResponse(created, status_code=201)
    except Refused as e:
        return JSONResponse({"detail": e.message}, 400)
    except Exception as exc:  # noqa: BLE001
        mapped = _store_error_json(exc)
        if mapped is not None:
            return mapped
        raise


async def scim_user_item(ctx: EnterpriseRouteCtx, request: Request):
    from ...enterprise.auth.helper_client import HelperRefused
    from ...setup_page import MAX_BODY, Refused, _store_error_json
    gate = await _scim_gate(ctx, request)
    if isinstance(gate, JSONResponse):
        return gate
    helper = gate
    try:
        uid = _valid_id(request.path_params.get("user_id", ""), "user_id")
        if request.method == "GET":
            r = await anyio.to_thread.run_sync(lambda: helper.ask("get", user_id=uid))
            item = r.get("user")
            if item is None:
                return JSONResponse({"detail": "Not found"}, 404)
            return JSONResponse(item, status_code=200)
        if request.method == "DELETE":
            demo.stop()
            try:
                r = await anyio.to_thread.run_sync(lambda: helper.ask("delete", user_id=uid))
            except HelperRefused as e:
                if e.status != 400:
                    raise
                return JSONResponse({"detail": e.error}, 400)
            if not r.get("deleted"):
                return JSONResponse({"detail": "Not found"}, 404)
            # the helper's SCIM delete revoked the sessions in its own transaction
            ctx.page.audit(request, f"SCIM deleted user {uid}")
            return Response(status_code=204)
        try:
            body = await http_body.read_json_object(request, MAX_BODY, allow_empty=False)
        except http_body.BodyTooLarge:
            return JSONResponse({"detail": http_body.too_large_text()}, 413)
        except http_body.BadBody as e:
            return JSONResponse({"detail": str(e)}, 400)
        demo.stop()
        try:
            r = await anyio.to_thread.run_sync(lambda: helper.ask("patch", user_id=uid, payload=body))
        except HelperRefused as e:
            if e.status == 413:
                return _scim_too_large()
            if e.status != 400:
                raise
            return JSONResponse({"detail": e.error}, 400)
        updated = r.get("user")
        if updated is None:
            return JSONResponse({"detail": "Not found"}, 404)
        # a deactivation or a role change revoked the sessions in the helper's SCIM transaction
        ctx.page.audit(request, f"SCIM updated user {uid}")
        return JSONResponse(updated, status_code=200)
    except Refused as e:
        return JSONResponse({"detail": e.message}, 400)
    except Exception as exc:  # noqa: BLE001
        mapped = _store_error_json(exc)
        if mapped is not None:
            return mapped
        raise


async def scim_groups(ctx: EnterpriseRouteCtx, request: Request):
    from ...setup_page import _store_error_json
    gate = await _scim_gate(ctx, request)
    if isinstance(gate, JSONResponse):
        return gate
    helper = gate
    try:
        r = await anyio.to_thread.run_sync(lambda: helper.ask("groups"))
        return JSONResponse(r.get("result") or {}, status_code=200)
    except Exception as exc:  # noqa: BLE001
        mapped = _store_error_json(exc)
        if mapped is not None:
            return mapped
        raise


def scim_routes(ctx: EnterpriseRouteCtx) -> list[Route]:
    async def _users(request: Request):
        return await scim_users(ctx, request)

    async def _user_item(request: Request):
        return await scim_user_item(ctx, request)

    async def _groups(request: Request):
        return await scim_groups(ctx, request)

    return [
        Route("/scim/v2/Users", _users, methods=["GET", "POST"]),
        Route("/scim/v2/Users/{user_id}", _user_item, methods=["GET", "PUT", "PATCH", "DELETE"]),
        Route("/scim/v2/Groups", _groups, methods=["GET"]),
    ]


ROUTE_SPECS = (
    ("/enterprise/users", users_list, "GET", False),
    ("/enterprise/users", users_create, "POST", True),
    ("/enterprise/users/{user_id}", users_update, "POST", True),
    ("/enterprise/users/{user_id}/password", users_password, "POST", True),
    ("/enterprise/users/{user_id}/reset-mfa", users_reset_mfa, "POST", True),
    ("/enterprise/users/{user_id}/mfa-enrol-code", users_mfa_enrol_code, "POST", True),
    ("/enterprise/users/{user_id}/credentials", users_credentials, "GET", False),
    ("/enterprise/users/{user_id}/delete", users_delete, "POST", True),
)
