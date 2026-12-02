"""HTTPS JSON API package for the Spoolwarden phone app, web unit, and intake station.

What lives here & how to add a route:
    - ``context.py``: ``AppContext`` dataclass holding service dependencies, printer/bridge
      managers, and ``core.hooks.get_providers()`` ports (``auth``, ``authorization``, ``audit``).
    - ``middleware.py``: Request body limit guards (``core.constants.BodyLimit``), auth/RBAC/step-up
      enforcement delegating to ``core.hooks``, scope tables, and exception-to-JSON mapping.
    - ``router.py``: Declarative ``RouteSpec`` mounter (``route()``, ``mount_routes()``).
    - ``routes_*.py``: Pure top-level route handlers grouped by domain (``routes_core``,
      ``routes_spools``, ``routes_printers``, ``routes_bridge``, ``routes_alerts``,
      ``routes_intake``, ``routes_enterprise``).

    To add a route:
    1. Write a top-level ``async def`` handler (<= 60 LOC) in the appropriate ``routes_*.py``
       module, reading dependencies from ``get_ctx(request)``.
    2. Add a ``route(method, path, handler, ...)`` entry to that module's ``ROUTES`` tuple
       (and to ``WEB_ROUTES`` / ``VIEWER_ROUTES`` / ``HA_CONTROL_ROUTES`` in ``middleware.py``
       if device-scoped tokens should reach it).
"""
from __future__ import annotations

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.routing import Route

from .. import config, labels, profiles_api, setup_page
from ..bridge import camera, mapping
from ..core.plugins import bootstrap_core_providers
from ..setup_console import languages_tab, voice_tab
from ..spoolman import Spoolman
from . import (
    routes_alerts,
    routes_bridge,
    routes_core,
    routes_enterprise,
    routes_intake,
    routes_printers,
    routes_spools,
)
from .context import build_context
from .middleware import (
    ENTERPRISE_WEB_ROUTES,
    HOME_WEB_ROUTES,
    VIEWER_ROUTES,
    WEB_ROUTES,
    _actor_name,
    _authed,
    _device_name,
    _gated,
)
from .router import mount_routes

__all__ = [
    "ENTERPRISE_WEB_ROUTES",
    "HOME_WEB_ROUTES",
    "VIEWER_ROUTES",
    "WEB_ROUTES",
    "_actor_name",
    "_device_name",
    "create_app",
]


def create_app(
    sm: Spoolman | None = None,
    claude=None,
    printers=None,
    camera_hub=None,
    mapper: mapping.Mapper | None = None,
    enabled_modules: frozenset[str] | None = None,
    setup: dict | None = None,
) -> Starlette:
    """Build the Starlette ASGI application for the Hub HTTP API and setup console."""
    bootstrap_core_providers()
    ctx = build_context(
        sm,
        claude=claude,
        printers=printers,
        camera_hub=camera_hub,
        mapper=mapper,
        enabled_modules=enabled_modules,
        setup=setup,
    )
    on = ctx.on
    printer_mod = "klipper" if "klipper" in on and "printers" not in on else "printers"
    printer_routes = [
        *mount_routes(routes_printers.ROUTES),
        *mount_routes(routes_bridge.ROUTES),
        *camera.routes(ctx.camera_hub, _authed),
    ]
    app = Starlette(
        routes=[
            *mount_routes(routes_core.ROUTES),
            *mount_routes(routes_enterprise.ROUTES),
            *mount_routes(routes_spools.ROUTES),
            *mount_routes(routes_alerts.ROUTES),
            *routes_intake.intake_routes(ctx),
            *voice_tab.kit_routes(_authed),
            *languages_tab.kit_routes(_authed),
            *[
                Route(r.path, _authed(r.handler) if r.auth == "token" else r.handler, methods=[r.method])
                for r in labels.kit_routes(lambda: ctx.sm, config.load)
            ],
            *_gated(printer_routes, printer_mod, on),
            *_gated(profiles_api.routes(_authed, ctx.sm), "presets", on),
            *setup_page.routes(
                ctx.printers if on & {"printers", "klipper"} else None,
                families={f for m, f in (("printers", "bambu"), ("klipper", "klipper")) if m in on},
                mapper=ctx.mapper if "printers" in on else None,
                spoolman=ctx.sm,
                camera_hub=ctx.camera_hub,
                **(ctx.setup or {}),
            ),
        ],
        exception_handlers={HTTPException: routes_core.http_error},
    )
    app.state.ctx = ctx
    return app
