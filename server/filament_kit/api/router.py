"""Declarative ``RouteSpec`` mounter building Starlette ``Route`` instances."""
from __future__ import annotations

import functools
from collections.abc import Callable, Iterable
from typing import Any

from starlette.requests import Request
from starlette.routing import Route

from ..core.constants import BodyLimit
from ..core.plugins import RouteSpec
from .middleware import _authed, _handle


def route(
    method: str,
    path: str,
    handler: Callable[..., Any],
    *,
    auth_policy: str = "paired",
    body_limit: int = BodyLimit.STANDARD_JSON,
) -> RouteSpec:
    """Create a declarative ``RouteSpec`` for an API endpoint."""
    return RouteSpec(
        method=method,
        path=path,
        handler=handler,
        auth_policy=auth_policy,
        body_limit=body_limit,
    )


def _wrap_spec(spec: RouteSpec) -> Callable[..., Any]:
    handler = spec.handler
    limit = spec.body_limit

    if limit is not None and limit != BodyLimit.STANDARD_JSON:
        @functools.wraps(handler)
        async def with_limit(request: Request):
            request.state.body_limit = limit
            return await handler(request)

        wrapped = with_limit
    else:
        wrapped = handler

    if spec.auth_policy == "public":
        return _handle(wrapped)
    return _authed(wrapped)


def mount_routes(specs: Iterable[RouteSpec]) -> list[Route]:
    """Mount an iterable of ``RouteSpec`` descriptors into Starlette ``Route`` objects."""
    return [Route(spec.path, _wrap_spec(spec), methods=[spec.method]) for spec in specs]
