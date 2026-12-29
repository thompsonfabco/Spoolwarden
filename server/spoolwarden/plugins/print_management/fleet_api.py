"""The browser and token APIs use the same user-sealed fleet projections."""
from hashlib import sha256

from starlette.concurrency import run_in_threadpool

from ... import modules
from ...enterprise import sessions, store
from ...enterprise.store.repos import production_fleet
from . import service
from .private_api import _proof, _reply, _scoped


def _read(request, proof):
    if not proof:
        return _reply({"error": "unauthorized"}, 401)
    pid = request.path_params.get("id")
    args = request.query_params
    try:
        if set(args) - ({"offset", "limit"} if pid else {"offset", "limit", "status"}):
            raise ValueError
        offset, limit = int(args.get("offset", 0)), int(args.get("limit", 25))
        status = args.get("status")
        if not 0 <= offset <= 1000000 or not 1 <= limit <= 100 or (pid and len(pid) > 160):
            raise ValueError
        if status not in (None, "online", "offline", "stale", "unsupported", "unknown"):
            raise ValueError
        data, code = _scoped(proof, lambda tx: production_fleet.read(tx, pid, status, offset, limit))
        return _reply(data if data is not None else {"error": "forbidden" if code == 403 else "not_found"}, code)
    except ValueError:
        return _reply({"error": "invalid_request"}, 422)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)


async def handle(request):
    return await run_in_threadpool(_read, request, _proof(request))


def hub_routes(page):
    async def handle_browser(request, body):
        user = getattr(request.state, "enterprise_user", None) or {}
        token = sessions.session_token(request.cookies)
        proof = (sha256(token.encode()).digest(), user["id"]) if token and user.get("id") else None
        return await run_in_threadpool(_read, request, proof)

    return [("/production/fleet" + suffix, handle_browser, "GET") for suffix in ("", "/{id}")]
