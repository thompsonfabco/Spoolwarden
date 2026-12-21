"""Scoped HTTP API for opt-in print management webhook subscriptions and replay."""
from __future__ import annotations

import contextlib
import json
from typing import Any

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_fleet, production_gateway_clients
from . import service, webhooks
from .companion import auth as companion_auth
from .private_api import _reply


def _owner_from(principal: companion_auth.PrincipalProof, actor: dict[str, Any]) -> str:
    owner = (
        actor.get("actor_id")
        or actor.get("owner_id")
        or actor.get("user_id")
        or principal.owner_id
        or principal.principal_id
    )
    return str(owner)


def _verify_pool_visible(tx, pool_id: str) -> None:
    list_fn = getattr(production_fleet, "list_fleet", None)
    if callable(list_fn):
        printers = list_fn(tx)
        if not any(p.get("pool_id") == pool_id for p in (printers or [])):
            raise webhooks.WebhookNotFoundError("pool_id not found")
        return
    offset = 0
    while True:
        data, code = production_fleet.read(tx, None, None, offset, 100)
        if code == 403 or data is None:
            raise store.PermissionDenied("production.fleet.view required")
        printers = data.get("printers") or []
        if any(p.get("pool_id") == pool_id for p in printers):
            return
        if not data.get("more") or not printers:
            break
        offset += len(printers)
    raise webhooks.WebhookNotFoundError("pool_id not found")


def _sub_visible(tx, principal: companion_auth.PrincipalProof, owner_id: str, sub: dict[str, Any]) -> bool:
    """Say whether the caller's project and pool scope covers one subscription."""
    project = str(sub.get("project_key") or "")
    pool = str(sub.get("pool_id") or "")
    if principal.principal_kind == "service_account":
        bound = companion_auth.resolve_companion_actor(
            tx, action="production.events.view", min_level=1, op="read_own", project=project
        )
        if bound is None:
            return False
    return production_gateway_clients.scope_match(
        tx,
        owner_id=owner_id,
        project_key=project,
        pool_id=None if pool in {"", "default", "*"} else pool,
    )


def _visible_or_none(tx, principal: companion_auth.PrincipalProof, actor: dict[str, Any], sub_id: str):
    """Return the caller's subscription, or None when it is missing or outside the caller's scope."""
    owner = _owner_from(principal, actor)
    sub = webhooks.get_subscription(sub_id, owner, tx=tx)
    if sub is None or not _sub_visible(tx, principal, owner, sub):
        return None
    return sub


def _owner_in_scope(tx, principal: companion_auth.PrincipalProof, actor: dict[str, Any], sub_id: str) -> str:
    """Return the caller's owner id once the subscription is known to sit inside the caller's scope."""
    owner = _owner_from(principal, actor)
    sub = webhooks.get_subscription(sub_id, owner, tx=tx)
    if sub is not None and not _sub_visible(tx, principal, owner, sub):
        raise webhooks.WebhookNotFoundError("webhook subscription not found")
    return owner


def _checked_write(principal: companion_auth.PrincipalProof, owner_id: str, check, *, project: str | None = None):
    """PostgreSQL: the opener of a change's write transaction, in the caller's own context. The session, the role and
    `check(tx, actor)` (the project, pool or subscription scope) are read again inside the transaction that makes the
    change, so a right taken away after the first check refuses it (403 or 404) and nothing is written. The owner
    must still be `owner_id`, the one the first check gave. None for the file store: it keeps its single check."""
    if not webhooks.in_database():
        return None

    @contextlib.contextmanager
    def opener():
        with companion_auth.scoped_write(principal, action="production.gateway.manage", min_level=2, op="status",
                                         project=project) as (tx, actor):
            if check(tx, actor) != owner_id:
                raise store.PermissionDenied("the owner changed between the check and the write")
            yield tx
    return opener


def _extract_sub_id(request) -> str | None:
    sub_id = (getattr(request, "path_params", None) or {}).get("id")
    if sub_id:
        return str(sub_id)
    path = request.url.path.rstrip("/")
    marker = "/webhooks/"
    if marker not in path:
        return None
    tail = path.split(marker, 1)[1]
    if not tail:
        return None
    return tail.split("/", 1)[0]


def _parse_json(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise webhooks.WebhookValidationError("invalid JSON request body") from exc
    if not isinstance(data, dict):
        raise webhooks.WebhookValidationError("JSON request body must be an object")
    return data


def _handle_sync(request, body_bytes: bytes):
    method = request.method.upper()
    method = "GET" if method == "HEAD" else method  # the routes declare GET; Starlette also routes HEAD here
    path = request.url.path.rstrip("/")
    principal = companion_auth.proof(request)
    if principal is None:
        return _reply({"error": "unauthorized"}, 401)
    sub_id = _extract_sub_id(request)

    try:
        if method == "GET" and sub_id is None:
            service.require_capability("webhooks", during_drain=True)
            subs = companion_auth.scoped_tx(
                principal,
                action="production.events.view",
                min_level=1,
                op="read_own",
                callback=lambda tx, actor: [
                    sub
                    for sub in webhooks.list_subscriptions(_owner_from(principal, actor), tx=tx)
                    if _sub_visible(tx, principal, _owner_from(principal, actor), sub)
                ],
            )
            return _reply({"api_version": webhooks.API_VERSION, "subscriptions": subs})

        if method == "GET" and sub_id is not None and not path.endswith("/replay"):
            service.require_capability("webhooks", during_drain=True)
            sub = companion_auth.scoped_tx(
                principal,
                action="production.events.view",
                min_level=1,
                op="read_own",
                callback=lambda tx, actor: _visible_or_none(tx, principal, actor, sub_id),
            )
            if sub is None:
                return _reply({"error": "not_found"}, 404)
            return _reply(sub)

        if method == "POST" and sub_id is None:
            service.require_capability("webhooks", during_drain=False)
            if principal.principal_kind != "user":
                return _reply({"error": "forbidden"}, 403)
            payload = _parse_json(body_bytes)
            raw_project = payload.get("project_key")
            raw_pool = payload.get("pool_id")
            project_key = str(raw_project).strip() if raw_project is not None else "default"
            pool_id = str(raw_pool).strip() if raw_pool is not None else "default"
            if project_key == "*" or pool_id == "*":
                return _reply(
                    {"error": "invalid_request", "detail": "wildcard project_key and pool_id are not allowed"},
                    400,
                )
            scoped_project = project_key if raw_project is not None and project_key else None

            def _authorize_in_tx(tx, actor):
                if raw_pool is not None and pool_id:
                    _verify_pool_visible(tx, pool_id)
                owner = _owner_from(principal, actor)
                if not production_gateway_clients.scope_match(
                    tx,
                    owner_id=owner,
                    project_key=project_key,
                    pool_id=pool_id if raw_pool is not None and pool_id else None,
                ):
                    raise store.PermissionDenied("project or pool outside the caller's scope")
                return owner

            owner_id = companion_auth.scoped_tx(
                principal,
                action="production.gateway.manage",
                min_level=2,
                op="status",
                project=scoped_project,
                callback=_authorize_in_tx,
            )
            sub = webhooks.create_subscription(
                owner_id=owner_id,
                url=payload.get("url", ""),
                event_kinds=payload.get("event_kinds") or [],
                project_key=project_key,
                pool_id=pool_id,
                description=payload.get("description", ""),
                opener=_checked_write(principal, owner_id, _authorize_in_tx, project=scoped_project),
            )
            return _reply(sub, 201)

        if method == "DELETE" and sub_id is not None and not path.endswith("/replay"):
            service.require_capability("webhooks", during_drain=True)
            if principal.principal_kind != "user":
                return _reply({"error": "forbidden"}, 403)
            owner_id = companion_auth.scoped_tx(
                principal,
                action="production.gateway.manage",
                min_level=2,
                op="status",
                callback=lambda tx, actor: _owner_in_scope(tx, principal, actor, sub_id),
            )
            sub = webhooks.revoke_subscription(sub_id, owner_id, opener=_checked_write(
                principal, owner_id, lambda tx, actor: _owner_in_scope(tx, principal, actor, sub_id)))
            if sub is None:
                return _reply({"error": "not_found"}, 404)
            return _reply(sub)

        if method == "POST" and sub_id is not None and path.endswith("/replay"):
            service.require_capability("webhooks", during_drain=False)
            if principal.principal_kind != "user":
                return _reply({"error": "forbidden"}, 403)
            payload = _parse_json(body_bytes)
            delivery_id = str(payload.get("delivery_id") or "").strip()
            if not delivery_id:
                raise webhooks.WebhookValidationError("delivery_id is required")
            owner_id = companion_auth.scoped_tx(
                principal,
                action="production.gateway.manage",
                min_level=2,
                op="status",
                callback=lambda tx, actor: _owner_in_scope(tx, principal, actor, sub_id),
            )
            res = webhooks.replay_delivery(sub_id, delivery_id, owner_id, opener=_checked_write(
                principal, owner_id, lambda tx, actor: _owner_in_scope(tx, principal, actor, sub_id)))
            return _reply(res)

        return _reply({"error": "not_found"}, 404)
    except webhooks.WebhookNotFoundError:
        return _reply({"error": "not_found"}, 404)
    except webhooks.WebhookRevokedError as exc:
        return _reply({"error": "revoked", "detail": str(exc)}, 409)
    except webhooks.WebhookLimitError as exc:
        return _reply({"error": "limit_exceeded", "detail": str(exc)}, 429)
    except webhooks.WebhookValidationError as exc:
        return _reply({"error": "invalid_request", "detail": str(exc)}, 422)
    except webhooks.WebhookStateError as exc:
        return _reply({"error": "state_unavailable", "detail": str(exc)}, 503)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except (store.StoreError, modules.ModuleError):
        return _reply({"error": "unavailable"}, 503)


async def handle(request):
    """Handle /api/production/v1/webhooks* requests when the opt-in extension is enabled."""
    if not await run_in_threadpool(service.capability_configured, "webhooks"):
        return _reply({"error": "not_found"}, 404)
    if request.method.upper() in {"POST", "PUT", "PATCH"}:
        try:
            body_bytes = await http_body.read_bytes(request, webhooks.MAX_PAYLOAD_BYTES)
        except http_body.BodyTooLarge:
            return _reply({"error": "payload_too_large"}, 413)
    else:
        body_bytes = b""
    return await run_in_threadpool(_handle_sync, request, body_bytes)
