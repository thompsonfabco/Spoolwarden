"""Authenticated registry of Hub-owned virtual endpoints. Configuration never opens a device connection."""
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_endpoints
from . import service
from .companion import auth as companion_auth
from .private_api import _proof, _reply, _scoped


def _binding(body):
    keys = [key for key in ("printer_id", "pool_id") if key in body]
    if not keys:
        return None, None
    if len(keys) != 1:
        raise ValueError
    key = keys[0]
    target = body[key]
    if not isinstance(target, str) or not 1 <= len(target) <= 160:
        raise ValueError
    return ("physical" if key == "printer_id" else "pool"), target


def _configure(request, proof, body):
    service.require_capability("core")
    kind, target = _binding(body)
    if request.method == "POST" and body.get("review") is True:
        if len(body) != 2 or not kind:
            raise ValueError
        digest = _scoped(proof, lambda tx: production_endpoints.review(tx, kind, target))
        return _reply({"binding_digest": digest}) if digest else _reply({"error": "not_available"}, 403)
    if not body or set(body) - {"slug", "display_name", "printer_id", "pool_id", "binding_digest", "revision", "enabled"}:
        raise ValueError
    if body.get("enabled", False) is not False:
        raise ValueError
    for key in ("slug", "display_name", "binding_digest"):
        if key in body and not isinstance(body[key], str):
            raise ValueError
    if kind and "binding_digest" not in body:
        raise ValueError
    revision = body.get("revision")
    if request.method == "PATCH":
        if type(revision) is not int or not 1 <= revision < 2**63 or len(body) < 2:
            raise ValueError
        endpoint_id = UUID(request.path_params["id"])
    else:
        if not kind or revision is not None or not {"slug", "display_name"} <= set(body):
            raise ValueError
        endpoint_id = None
    token, user_id = proof
    with store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
        outcome, eid, new_revision = production_endpoints.configure(tx, endpoint_id, revision,
            body.get("slug"), body.get("display_name"), kind, target, body.get("binding_digest"))
    if outcome != "ok":
        message, status = {"missing": ("not_found", 404), "denied": ("fresh_admin_assurance_required", 403),
                           "review": ("review_required", 409), "invalid": ("invalid_configuration", 422)}[outcome]
        return _reply({"error": message}, status)
    return _reply({"id": str(eid), "revision": new_revision, "enabled": False}, 200 if endpoint_id else 201)


def _client_page(request, offset, limit):
    """The endpoints a bound service account (a native slicer or companion agent) may use, or None."""
    client = companion_auth.proof(request)
    if client is None or client.principal_kind != "service_account":
        return None
    service.require_capability("core", during_drain=True)
    with store.get("service").read.service_account(client.token_hash, client.client_ip, consistency="fresh") as (tx, row):
        if not row or row.service_account_id != client.principal_id:
            raise store.PermissionDenied("service account unavailable")
        return production_endpoints.client_page(tx, offset, limit)


async def _handle(request):
    proof = _proof(request)
    if proof is None and request.method in ("GET", "HEAD"):
        try:
            offset, limit = int(request.query_params.get("offset", 0)), int(request.query_params.get("limit", 50))
            if not 0 <= offset <= 1000000 or not 1 <= limit <= 100:
                raise ValueError
            rows = await run_in_threadpool(_client_page, request, offset, limit)
        except ValueError:
            return _reply({"error": "invalid_request"}, 422)
        except store.PermissionDenied:
            return _reply({"error": "forbidden"}, 403)
        except modules.ModuleError:
            return _reply({"error": "unavailable"}, 503)
        if rows is not None:
            return _reply({"endpoints": rows})
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        if request.method in ("GET", "HEAD"):
            offset, limit = int(request.query_params.get("offset", 0)), int(request.query_params.get("limit", 50))
            if not 0 <= offset <= 1000000 or not 1 <= limit <= 100:
                raise ValueError
            rows = await run_in_threadpool(_scoped, proof, lambda tx: production_endpoints.page(tx, offset, limit))
            return _reply({"endpoints": rows}) if rows is not None else _reply({"error": "forbidden"}, 403)
        body = await http_body.read_json_object(request, http_body.SMALL_JSON_CAP)
        return await run_in_threadpool(_configure, request, proof, body)
    except (ValueError, http_body.BadBody):
        return _reply({"error": "invalid_request"}, 422)
    except modules.ModuleError:
        return _reply({"error": "unavailable"}, 503)
