"""Scoped human review of source usage evidence."""
import json

from starlette.concurrency import run_in_threadpool

from ... import http_body, modules
from ...enterprise import store
from ...enterprise.store.repos import production_usage
from . import service
from .jobs_api import _control_fields, _fields, _result, _text, _uuid
from .private_api import _proof, _reply, _scoped


def _run(request, proof, body):
    cfg = service.require_capability("core", during_drain=True)
    if not service.capability_enabled("manual_execution", cfg, during_drain=True):
        raise modules.ModuleError("usage reconciliation is unavailable")
    if request.method in ("GET", "HEAD"):
        query = request.query_params
        if set(query) - {"after", "limit"} or len(query.multi_items()) != len(query):
            raise ValueError
        after = _uuid(query["after"]) if "after" in query else None
        limit = int(query.get("limit", "50"))
        if not 1 <= limit <= 100:
            raise ValueError
        return _result(_scoped(proof, lambda tx: production_usage.page(tx, after, limit)))
    _fields(body, {"attempt_id", "reason"})
    attempt = _uuid(body["attempt_id"])
    reason = _text(body["reason"], 512).strip()
    if not reason or request.query_params:
        raise ValueError
    with store.get("service").write.user(proof[0], expected_user_id=proof[1]) as (tx, _):
        return _result(production_usage.resolve(tx, _uuid(request.path_params["id"]), attempt, reason))


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        body = {}
        if request.method == "POST":
            raw = await http_body.read_bytes(request, http_body.DEFAULT_JSON_CAP)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_control_fields)
        return await run_in_threadpool(_run, request, proof, body)
    except http_body.BodyTooLarge:
        return _reply({"error": "request_too_large"}, 413)
    except (ValueError, OverflowError, RecursionError):
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (OSError, modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)
