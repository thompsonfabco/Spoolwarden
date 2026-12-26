"""HTTPS JSON API package for the Spoolwarden phone app, web unit, and intake station.

What lives here & how to add a route:
    - ``context.py``: ``AppContext`` dataclass holding service dependencies, printer/bridge
      managers, and ``core.hooks.get_providers()`` ports (``auth``, ``authorization``, ``audit``).
    - ``middleware.py``: Request body limit guards (``core.constants.BodyLimit``), auth/RBAC/step-up
      enforcement delegating to ``core.hooks``, scope tables, and exception-to-JSON mapping.
    - ``router.py``: Declarative ``RouteSpec`` mounter (``route()``, ``mount_routes()``).
    - ``routes_*.py``: Pure top-level route handlers grouped by domain (``routes_core``,
      ``routes_spools``, ``routes_printers``, ``routes_bridge``, ``routes_alerts``,
      ``routes_intake``, ``routes_enterprise``, ``routes_inventory``, ``routes_security``,
      ``routes_web_unit``).

    To add a route:
    1. Write a top-level ``async def`` handler (<= 60 LOC) in the appropriate ``routes_*.py``
       module, reading dependencies from ``get_ctx(request)``.
    2. Add a ``route(method, path, handler, ...)`` entry to that module's ``ROUTES`` tuple
       (and to ``WEB_ROUTES`` / ``VIEWER_ROUTES`` / ``HA_CONTROL_ROUTES`` in ``middleware.py``
       if device-scoped tokens should reach it).
"""
from __future__ import annotations

import logging

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.routing import Route

from .. import config, labels, profiles_api, setup_page
from ..bridge import camera, family, mapping
from ..core.plugins import RouteSpec, bootstrap_core_providers, discover_plugins
from ..setup_console import languages_tab, voice_tab
from ..spoolman import Spoolman
from . import (
    routes_alerts,
    routes_bridge,
    routes_core,
    routes_enterprise,
    routes_intake,
    routes_inventory,
    routes_oauth,
    routes_printers,
    routes_push,
    routes_security,
    routes_web_station,
    routes_spools,
    routes_web_unit,
)
from .commit_unknown import TellUnconfirmed
from .context import build_context
from .middleware import (
    ENTERPRISE_WEB_ROUTES,
    HOME_WEB_ROUTES,
    VIEWER_ROUTES,
    WEB_ROUTES,
    WEB_SAVE_ROUTES,
    _actor_name,
    _authed,
    _device_name,
    _gated,
    stream_still,
)
from .path_check import RefuseControlPaths
from .router import mount_routes

__all__ = [
    "ENTERPRISE_WEB_ROUTES",
    "HOME_WEB_ROUTES",
    "VIEWER_ROUTES",
    "WEB_ROUTES",
    "WEB_SAVE_ROUTES",
    "_actor_name",
    "_device_name",
    "create_app",
]

log = logging.getLogger(__name__)    # the API package's logger


def _plugin_api_routes(existing_routes: list[Route], on: frozenset[str]) -> list[Route]:
    """Mount non-colliding ``api_routes`` from trusted built-in plugins, gated by module."""
    existing: set[tuple[str, str]] = set()
    for r in existing_routes:
        path = getattr(r, "path", None)
        methods = getattr(r, "methods", None) or ()
        if path is not None:
            for m in methods:
                if m.upper() != "HEAD":
                    existing.add((m.upper(), path))
    try:
        discovered = discover_plugins(include_entry_points=False)
    except Exception:  # noqa: BLE001
        log.warning("api: plugin discovery failed", exc_info=True)
        return []
    routes: list[Route] = []
    for plugin in discovered.values():
        if not plugin.trusted:
            continue
        fresh: list[RouteSpec] = []
        for spec in plugin.api_routes:
            key = (spec.method.upper(), spec.path)
            if key in existing:
                continue
            existing.add(key)
            fresh.append(spec)
        if fresh:
            routes.extend(_gated(mount_routes(fresh), plugin.meta.name, on))
    return routes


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
        *camera.routes(ctx.camera_hub, _authed, stream_still),
    ]
    routes: list[Route] = [
        *mount_routes(routes_core.ROUTES),
        *mount_routes(routes_enterprise.ROUTES),
        *mount_routes(routes_spools.ROUTES),
        *mount_routes(routes_inventory.ROUTES),
        *mount_routes(routes_security.ROUTES),
        *mount_routes(routes_alerts.ROUTES),
        *mount_routes(routes_web_unit.ROUTES),
        *mount_routes(routes_push.ROUTES),
        *mount_routes(routes_oauth.ROUTES),
        *mount_routes(routes_web_station.ROUTES),
        *routes_intake.intake_routes(ctx),
        *voice_tab.kit_routes(_authed),
        *languages_tab.kit_routes(_authed),
        *[
            Route(r.path, _authed(r.handler) if r.auth == "token" else r.handler, methods=[r.method])
            for r in labels.kit_routes(lambda: ctx.sm, config.load)
        ],
        *(printer_routes if isinstance(ctx.printers, family.Printers) and ctx.printers.extension_names()
          else _gated(printer_routes, printer_mod, on)),
        *_gated(profiles_api.routes(_authed, ctx.sm), "presets", on),
        *setup_page.routes(
            ctx.printers if on & {"printers", "klipper"} or (
                isinstance(ctx.printers, family.Printers) and ctx.printers.extension_names()) else None,
            families={f for m, f in (("printers", "bambu"), ("klipper", "klipper")) if m in on}
            | (set(ctx.printers.extension_names()) if isinstance(ctx.printers, family.Printers) else set()),
            mapper=ctx.mapper if "printers" in on else None,
            spoolman=ctx.sm,
            camera_hub=ctx.camera_hub,
            **(ctx.setup or {}),
        ),
    ]
    routes.extend(_plugin_api_routes(routes, on))
    app = Starlette(
        routes=routes,
        middleware=[Middleware(RefuseControlPaths),    # before any route or access check
                    Middleware(TellUnconfirmed)],
        exception_handlers={HTTPException: routes_core.http_error},
    )
    app.state.ctx = ctx
    return app
