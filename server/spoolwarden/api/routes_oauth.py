"""The web unit's connector sign-ins (OAuth state, C29) in ENTERPRISE_PG.

Responsibility: the one writer of the state when it lives in PostgreSQL (`enterprise.store.repos.connector`). Only the
web unit's own pairing may call these routes (`middleware.WEB_ONLY_PATHS`; `_device_kind` again here). In HOME and
LEGACY_SPLIT they answer 404 `not_here`: the web unit keeps `oauth.xml` itself there. A change that takes away a code
or refresh token already used answers 409 `oauth_used` and changes nothing; a `revocation` ignores one that is gone."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import moved_store, pairing
from .middleware import _device_kind, _err, _json
from .router import route

PREFIX = "/api/oauth/web/"  # every route of this file
NOT_HERE = "The connector sign-ins are kept by the web unit in this mode."  # the 404 outside ENTERPRISE_PG
USED = "The code or token was already used."  # the 409 of a second use


class _Unpaired(Exception):
    """The web unit's pairing was removed after the route's first check."""


def _checked(body: dict) -> tuple[dict, dict]:
    """`put` and `remove` of a change; ValueError for any other shape."""
    from ..enterprise.store.repos import connector
    names = ("clients", *connector.KINDS)
    put, remove = body.get("put") or {}, body.get("remove") or {}
    if not isinstance(put, dict) or not isinstance(remove, dict) or not set(put) | set(remove) <= set(names):
        raise ValueError("put and remove name clients, codes, access, refresh or used")
    for name, entries in put.items():
        if not isinstance(entries, dict) or not all(isinstance(entry, dict) for entry in entries.values()):
            raise ValueError(f"put.{name} must be an object of objects")
        if name == "clients":
            continue
        for entry in entries.values():
            expires = entry.get("expires_at")
            if not isinstance(entry.get("client_id"), str) or not (
                    expires is None or type(expires) in (int, float) and 0 <= expires < 2 ** 40):
                raise ValueError(f"put.{name}: client_id and expires_at are needed")
    for name, keys in remove.items():
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ValueError(f"remove.{name} must be a list of keys")
    return put, remove


async def _device(request: Request) -> str | None:
    """The web unit's device id; None for any other caller."""
    device = getattr(request.state, "device", None)
    if not device or await run_in_threadpool(_device_kind, device, "web") != "web":
        return None
    return str(device)


def _answer(out: dict | None) -> JSONResponse:
    if out is None:
        return _err(404, "not_here", NOT_HERE)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def oauth_state(request: Request) -> JSONResponse:
    if await _device(request) is None:
        return _err(403, "forbidden", "this route is for the web unit only")

    def run() -> dict | None:
        if not moved_store.in_database("C29"):    # MIGRATING and RECOVERY_REQUIRED raise their refusal
            return None
        from ..enterprise.store.repos import connector
        with moved_store.read() as tx:
            return connector.state(tx)
    return _answer(await run_in_threadpool(run))


async def oauth_change(request: Request) -> JSONResponse:
    device = await _device(request)
    if device is None:
        return _err(403, "forbidden", "this route is for the web unit only")
    body = await _json(request)

    def run() -> dict | None:
        if not moved_store.in_database("C29"):
            return None
        from ..enterprise.store.repos import connector
        put, remove = _checked(body)
        with moved_store.write() as tx:
            if not pairing.web_unit_in(tx, device):    # unpaired after the first check: nothing changes (T05-3)
                raise _Unpaired()
            connector.change(tx, put, remove, actor=f"device:{device}", revocation=body.get("revocation") is True)
        return {"ok": True}

    from ..enterprise.store.repos import connector
    try:
        return _answer(await run_in_threadpool(run))
    except connector.AlreadyUsed:
        return _err(409, "oauth_used", USED)
    except _Unpaired:
        return _err(403, "forbidden", "this route is for the web unit only")
    except ValueError as e:
        return _err(400, "invalid", str(e))


ROUTES = (  # also in middleware.WEB_ROUTES and WEB_ONLY_PATHS, and in rbac.route_permission
    route("POST", PREFIX + "state", oauth_state),
    route("POST", PREFIX + "change", oauth_change),
)
