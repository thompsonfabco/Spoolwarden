"""Dynamic plugin discovery for Hub tabs, backend routes, and static plugin assets."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import datastore_mode
from ..core.plugins import HubPlugin, HubTabSpec, RouteSpec, discover_plugins

log = logging.getLogger(__name__)


def _safe_discover() -> dict[str, HubPlugin]:
    try:
        return discover_plugins(include_entry_points=False)
    except Exception:  # noqa: BLE001
        log.warning("setup_page: plugin discovery failed", exc_info=True)
        return {}


def discover_hub_tabs(plugins: dict[str, HubPlugin] | None = None) -> list[dict[str, Any]]:
    """Return sorted HubTabSpec descriptors across all discovered plugins."""
    found = plugins if plugins is not None else _safe_discover()
    tabs: list[tuple[int, str, str, HubTabSpec]] = []
    for plugin_name, plugin in found.items():
        if not plugin.trusted:
            continue
        for tab in plugin.hub_tabs:
            tabs.append((tab.order, tab.tab_id, plugin_name, tab))
    tabs.sort(key=lambda row: (row[0], row[1]))
    return [
        {
            "plugin": plugin_name,
            "tab_id": tab.tab_id,
            "title": tab.title,
            "group": tab.group,
            "js_entry": tab.js_entry,
            "css_files": list(tab.css_files),
            "order": tab.order,
        }
        for _order, _tid, plugin_name, tab in tabs
    ]


def _plugin_asset_url(plugin_name: str, asset: str) -> str | None:
    if not asset or "\\" in asset or asset.startswith("//"):
        return None
    if "://" in asset or ":" in asset.split("/", 1)[0]:
        return None
    if asset.startswith("/") and not asset.startswith("//"):
        return asset
    return f"/setup/plugins/{plugin_name}/{asset}"


def plugin_asset_urls(plugins: dict[str, HubPlugin] | None = None) -> tuple[list[str], list[str]]:
    """Return `(css_urls, js_urls)` declared by discovered plugins' HubTabSpecs."""
    found = plugins if plugins is not None else _safe_discover()
    css_urls: list[str] = []
    js_urls: list[str] = []
    for tab in discover_hub_tabs(found):
        plugin_name = tab["plugin"]
        plugin = found.get(plugin_name)
        if plugin is not None and not plugin.trusted:
            continue
        for css in tab["css_files"]:
            url = _plugin_asset_url(plugin_name, css)
            if url and url not in css_urls:
                css_urls.append(url)
        js = tab["js_entry"]
        if js:
            url = _plugin_asset_url(plugin_name, js)
            if url and url not in js_urls:
                js_urls.append(url)
    return css_urls, js_urls


_WRITE_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


def _gate_handler(handler, module_name: str):
    async def _gated(request: Request, body: dict) -> Any:
        from .. import config, modules

        if module_name not in modules.enabled(config.load()):
            return JSONResponse({"error": f"the {module_name} module is disabled"}, status_code=403)
        return await handler(request, body)

    return _gated


def _guard_handler(
    page,
    handler,
    *,
    write: bool | str,
    raw: bool = False,
    gate_module: str | None = None,
    body_limit: int | None = None,
):
    if getattr(handler, "_guarded", False):
        if gate_module:
            if hasattr(handler, "_inner_fn") and hasattr(handler, "_guard_opts"):
                w, r = handler._guard_opts
                return page.guard(
                    _gate_handler(handler._inner_fn, gate_module),
                    write=w,
                    raw=r,
                    body_limit=body_limit,
                )

            async def _gated_guarded(request: Request) -> Response:
                from .. import config, modules

                if gate_module not in modules.enabled(config.load()):
                    return JSONResponse({"error": f"the {gate_module} module is disabled"}, status_code=403)
                return await handler(request)

            _gated_guarded._guarded = True
            return _gated_guarded
        return handler
    inner = _gate_handler(handler, gate_module) if gate_module else handler
    return page.guard(inner, write=write, raw=raw, body_limit=body_limit)


def _wrap_hub_route_entry(
    page,
    entry: Any,
    existing_keys: set[tuple[str, str]],
    *,
    gate_module: str | None = None,
) -> Route | None:
    if isinstance(entry, Route):
        methods = tuple(sorted(entry.methods or ()))
        check_methods = [m.upper() for m in methods if m.upper() != "HEAD"] or ["GET"]
        if any((entry.path, m) in existing_keys for m in check_methods):
            return None
        for m in check_methods:
            existing_keys.add((entry.path, m))
        is_write = any(m in _WRITE_METHODS for m in check_methods)
        wrapped = _guard_handler(page, entry.endpoint, write=is_write, gate_module=gate_module)
        return entry if wrapped is entry.endpoint else Route(entry.path, wrapped, methods=entry.methods)
    if isinstance(entry, RouteSpec):
        method = entry.method.upper()
        full_path = entry.path if entry.path.startswith("/setup/") else "/setup/api" + entry.path
        key = (full_path, method)
        if key in existing_keys:
            return None
        existing_keys.add(key)
        # auth_policy trust boundaries passed to SetupPage.guard:
        #   "helper"          -> write="helper": root-helper-backed write (code or trusted cookie; setup_code_fallback rules apply)
        #   "write" / "admin" -> write=True ("admin" is an alias for "write"): mutating admin guard (CSRF + admin/code auth)
        #   "raw"             -> raw=True: handler receives raw Request instead of parsed JSON body (used for uploads/webhooks)
        #   default / None    -> write=False: read guard (LAN/enterprise session check without write-level elevation)
        if entry.auth_policy == "helper":
            write: bool | str = "helper"
        elif entry.auth_policy in ("write", "admin") or method in _WRITE_METHODS:
            write = True
        else:
            write = False
        raw = entry.auth_policy == "raw"
        wrapped = _guard_handler(
            page,
            entry.handler,
            write=write,
            raw=raw,
            gate_module=gate_module,
            body_limit=entry.body_limit,
        )
        return Route(full_path, wrapped, methods=[method])
    if isinstance(entry, tuple) and len(entry) >= 3:
        path, handler, method = entry[0], entry[1], str(entry[2]).upper()
        full_path = path if path.startswith("/setup/") else "/setup/api" + path
        key = (full_path, method)
        if key in existing_keys:
            return None
        existing_keys.add(key)
        wrapped = _guard_handler(page, handler, write=method in _WRITE_METHODS, gate_module=gate_module)
        return Route(full_path, wrapped, methods=[method])
    return None


def plugin_hub_routes(
    page,
    *,
    plugins: dict[str, HubPlugin] | None = None,
    existing_keys: set[tuple[str, str]] | None = None,
    enabled_modules: frozenset[str] | set[str] | None = None,
) -> list[Route]:
    """Build Starlette routes from discovered plugins' `hub_routes`."""
    found = plugins if plugins is not None else _safe_discover()
    seen = set(existing_keys or ())
    routes: list[Route] = []
    for plugin in found.values():
        if not plugin.trusted:
            continue
        if enabled_modules is not None and plugin.meta.name not in enabled_modules:
            continue
        gate_module = plugin.meta.name if (enabled_modules is None and not getattr(plugin.meta, "always_on", False)) else None
        for entry in plugin.hub_routes:
            if callable(entry) and not isinstance(entry, Route):
                for sub in entry(page):
                    r = _wrap_hub_route_entry(page, sub, seen, gate_module=gate_module)
                    if r is not None:
                        routes.append(r)
            else:
                r = _wrap_hub_route_entry(page, entry, seen, gate_module=gate_module)
                if r is not None:
                    routes.append(r)
    return routes


_ASSET_MEDIA_TYPES = {
    ".js": "text/javascript",
    ".css": "text/css",
}


def plugin_static_routes(
    page,
    *,
    plugins: dict[str, HubPlugin] | None = None,
) -> list[Route]:
    """Expose `/setup/plugins/<name>/{path:path}` for plugins that declare a `static_dir`."""
    from .proxy import auth_settings, trusted_proxy_nets
    from .auth_gate import _is_store_unavailable, _store_error_json, asset_unavailable

    found = plugins if plugins is not None else _safe_discover()
    routes: list[Route] = []
    for plugin_name, plugin in found.items():
        if not plugin.trusted:
            continue
        if plugin.static_dir is None:
            continue
        base_dir = Path(plugin.static_dir).resolve()

        @datastore_mode.one_settings_reading
        async def _serve_plugin_asset(request: Request, _base: Path = base_dir) -> Response:
            try:
                await anyio.to_thread.run_sync(trusted_proxy_nets)
                lan_ok = await anyio.to_thread.run_sync(page._lan, request)
                if lan_ok:
                    await anyio.to_thread.run_sync(auth_settings)   # a file needs no session: damaged settings refuse
            except Exception as exc:  # noqa: BLE001
                if _is_store_unavailable(exc):
                    return asset_unavailable(exc)
                mapped = _store_error_json(exc)
                if mapped is not None:
                    return mapped
                raise
            if not lan_ok:
                return Response(status_code=403)
            rel = request.path_params.get("file_path", "")
            target = (_base / rel).resolve()
            if not target.is_relative_to(_base) or not target.is_file():
                return Response(status_code=404)
            media = _ASSET_MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
            return Response(
                target.read_bytes(),
                media_type=media,
                headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
            )

        routes.append(Route(f"/setup/plugins/{plugin_name}/{{file_path:path}}", _serve_plugin_asset, methods=["GET"]))
    return routes


def manifest_route(page) -> Route:
    """Expose `GET /setup/api/plugins/manifest` returning discovered Hub tabs."""
    async def _manifest(_request: Request, _body: dict) -> JSONResponse:
        return JSONResponse({"tabs": discover_hub_tabs()}, headers={"Cache-Control": "no-store"})

    return Route("/setup/api/plugins/manifest", page.guard(_manifest), methods=["GET"])
