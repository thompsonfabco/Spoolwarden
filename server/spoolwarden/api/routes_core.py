"""Core server status, hub overview, health, analytics, and APK download routes."""
from __future__ import annotations

import functools
import hashlib
import stat

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

from .. import API_VERSION, __version__, analytics, config, health, hub_view, pairing
from .context import get_ctx
from .middleware import APK_TYPE, BadRequest, _apk_version, _current_checks, _enterprise_info, _err, _http_error
from .router import route
from .routes_enterprise import _client_ctx


def _caller_host(request: Request) -> str | None:
    raw = (request.headers.get("host") or "").split(",")[0].strip()
    host = raw.rsplit(":", 1)[0] if ":" in raw and not raw.endswith("]") else raw
    return host or None


def _number(q, name: str, kind=int):
    raw = q.get(name)
    if raw in (None, ""):
        return None
    try:
        return kind(raw)
    except ValueError:
        raise BadRequest(f"{name} must be a number", name) from None


def info_body(ctx, request: Request | None = None) -> dict:
    from .. import demo, languages, moved_store
    from ..setup_page.proxy import auth_settings
    from .. import enterprise
    with moved_store.shared():    # the settings, the Hub's id and its language: one read transaction
        c = auth_settings()
        look, hub_id, language = config.look(c), pairing.hub_id(), languages.hub_code()
    auth = enterprise.auth_enabled(on="enterprise" in ctx.on)
    client = _client_ctx(request, client_type="api", surface="api") if request is not None and auth else None
    return {
        "name": c["server_name"],
        "version": __version__,
        "api": API_VERSION,
        "apk_version": _apk_version(),
        "modules": sorted(ctx.on),
        "look": look,
        "hub_id": hub_id,
        "enterprise": _enterprise_info(c, ctx.on, client),
        "demo": demo.is_on(),
        "language": language,
    }


async def info(request: Request):
    ctx = get_ctx(request)
    return JSONResponse(await run_in_threadpool(info_body, ctx, request))


async def ready(request: Request):
    from .. import datastore_status, readiness

    body = await run_in_threadpool(readiness.probe)
    stopped = await run_in_threadpool(datastore_status.stopped_move, str(body.get("reason", "")))
    if stopped:     # the reason word stays; only what to do is the stopped run's
        body = {**body, "action": stopped[1]}
    return JSONResponse(body, status_code=200 if body["ready"] else 503, headers={"Cache-Control": "no-store"})


async def datastore_status_get(request: Request):
    from .. import datastore_status, hub_view, readiness

    principal = getattr(request.state, "principal", None)     # a restricted session sees no Checks

    def view():
        if principal is not None and principal.restrictions:
            return datastore_status.withheld(readiness.probe)
        return datastore_status.view(ready=readiness.probe, last_backup=hub_view.last_backup)

    return JSONResponse(await run_in_threadpool(view), headers={"Cache-Control": "no-store"})


async def hub_get(request: Request):
    if request.query_params.get("view") == "inventory-origin":
        from .. import demo, inventory_identity
        from .middleware import _rbac_denied
        if getattr(request.state, "paired_device_scope", None) != "web":
            return _err(403, "forbidden", "This inventory identity is for the paired web unit.")
        caller = getattr(request.state, "rbac_caller", None)
        if caller and await run_in_threadpool(_rbac_denied, caller, "GET", "/api/spools"):
            return _err(403, "forbidden", "Inventory access is required.")

        def origin():
            client = get_ctx(request).sm
            backend = getattr(client, "inventory_backend_key", None)
            if not isinstance(backend, str):
                return {}
            is_demo = demo.is_on()
            return {"selection": inventory_identity.selection_key(backend, client.base_url, is_demo),
                    "authority": inventory_identity.web_draft_authority(backend, client.base_url, is_demo)}

        return JSONResponse(await run_in_threadpool(origin))
    host = _caller_host(request)
    return JSONResponse(
        await run_in_threadpool(
            lambda: hub_view.build(
                host=host,
                this_device=request.state.device,
                getting_started=hub_view.getting_started_counts(),
            )
        )
    )


async def health_get(request: Request):
    days = _number(request.query_params, "days")
    if days is None:
        days = 7
    if days not in (7, 30):
        raise BadRequest("days must be 7 or 30", "days")

    from .. import datastore_mode
    mode = datastore_mode.health_fields()
    if mode["state"] != "ok":       # MIGRATING and RECOVERY_REQUIRED answer 503 with the reason
        # Use the same snapshot for both parts of the response, even during a mode change.
        fields = {key: mode[key] for key in ("reason", "mode", "action", "message")}
        code = datastore_mode.REFUSAL_CODE
        return JSONResponse({"error": code, "code": code, **fields, "datastore": mode}, 503,
                            headers={"Cache-Control": "no-store"})

    def view():     # the checks read config and probe services: both run in the worker thread, not on the event loop
        out = health.health_view(days=days, current_checks=_current_checks())
        if isinstance(out, dict):
            out["datastore"] = mode     # the mode (and the reason when not healthy) on /api/health
        return out

    return JSONResponse(await run_in_threadpool(view))


async def analytics_get(request: Request):
    ctx = get_ctx(request)
    months = _number(request.query_params, "months")
    if months is None:
        months = 12
    if not 1 <= months <= 13:
        raise BadRequest("months must be 1 to 13", "months")
    printer = (request.query_params.get("printer") or "").strip() or None
    include_telemetry = request.query_params.get("telemetry") == "1"

    def build():
        result = analytics.view(months=months, printer=printer, sm=ctx.sm)
        if include_telemetry and ctx.telemetry is not None:
            keys = tuple(row["month"] for row in result["months"])
            result["telemetry"] = ctx.telemetry.monthly(keys, printer=printer)
        return result

    return JSONResponse(await run_in_threadpool(build))


APK_DIGEST_HEADER = "X-Content-SHA256"  # the SHA-256 of the whole package; the app checks what it downloaded against it


@functools.lru_cache(maxsize=4)
def _file_digest(path: str, *_identity: int) -> str:
    """The SHA-256 of `path`; `_identity` (inode, size, time) makes a replaced file hashed anew."""
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _apk_on_disk(path):
    """(stat, SHA-256) of the app package, or None when there is none."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st, _file_digest(str(path), st.st_ino, st.st_size, st.st_mtime_ns)


async def apk(request: Request):
    f = config.paths().opt / "app" / "filament-kit.apk"
    found = await run_in_threadpool(_apk_on_disk, f)
    if found is None:
        return _err(404, "not_found", "no app package is installed on this server")
    st, digest = found
    return FileResponse(f, media_type=APK_TYPE, filename="spoolwarden.apk", stat_result=st,
                        headers={APK_DIGEST_HEADER: digest})


async def http_error(request: Request, exc: HTTPException):
    return _http_error(exc)


ROUTES = (
    route("GET", "/api/info", info, auth_policy="public"),
    route("GET", "/api/ready", ready, auth_policy="public"),
    route("GET", "/api/hub", hub_get),
    route("GET", "/api/health", health_get),
    route("GET", "/api/datastore-status", datastore_status_get),   # answers in every mode
    route("GET", "/api/analytics", analytics_get),
    route("GET", "/app.apk", apk, auth_policy="public"),
)
