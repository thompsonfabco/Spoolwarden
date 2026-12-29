"""The Security settings of the Hub API, read-only: they are changed on the Hub page and at its terminal."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import security_view
from .router import route


async def security_get(request: Request):
    """Each built Security setting and its state now (`security_view`): no address, name or secret."""
    return JSONResponse(await run_in_threadpool(security_view.answer))


ROUTES = (      # the route `api.create_app` mounts (also listed in `WEB_ROUTES` for the web unit)
    route("GET", "/api/security", security_get),
)
