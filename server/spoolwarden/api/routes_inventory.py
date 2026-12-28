"""Inventory administration routes both apps use: state, import report, field definitions, currency, vendor edit,
delete an unused filament or vendor, and the sample-data start. Paired-device auth like `/api/spools`; writes go to the
inventory service through `ctx.sm`; nothing here reaches the root helper (D17)."""
from __future__ import annotations

import logging
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import config, datastore_mode, demo, hub_view, redact
from ..inventory import admin
from .context import get_ctx
from .middleware import BadRequest, _err, _json
from .router import route

log = logging.getLogger("spoolwarden.api")      # this module's logger

OLD_DATA_DIR = Path("/var/lib/spoolman")      # the managed old inventory's data folder, listed as old data while it exists


def _safe(what: str, fn, default):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - one part must not take the answer down
        if datastore_mode.refusal_from(exc) is not None:
            raise
        log.debug("inventory state: cannot read %s", what, exc_info=True)
        return default


def _hide(value, known):
    """`value` with every text in it cleaned of addresses and serials (the Overview's rule for a locked page)."""
    if isinstance(value, str):
        return redact.text(value, known)
    if isinstance(value, (list, tuple)):          # a report may keep tuples; the answer is JSON, so lists
        return [_hide(v, known) for v in value]
    if isinstance(value, dict):
        return {k: _hide(v, known) for k, v in value.items()}
    return value


def _report():
    from .. import inventory_migration
    read = getattr(inventory_migration, "read_report", None)
    return read() if read is not None else None


def _empty(sm) -> bool:
    """No vendor, filament or spool (archived spools count); False when the inventory cannot be read."""
    return not any(sm.get(path) for path in ("vendor?limit=1", "filament?limit=1", "spool?allow_archived=true&limit=1"))


def _pending(report) -> list[dict]:
    from .. import inventory_migration

    return [{"printer_id": p.printer_id, "name": p.name, "server": p.server, "reason": p.reason}
            for p in inventory_migration.pending_now(getattr(report, "printers_pending", None))]


def _old_data() -> list[dict]:
    from .. import inventory_migration
    rows = [{"name": a.path.name, "kind": a.kind, "date": a.date, "size": a.size}
            for a in inventory_migration.aside_stores()]
    if OLD_DATA_DIR.is_dir():
        size = sum(f.stat().st_size for f in OLD_DATA_DIR.rglob("*") if f.is_file())
        rows.append({"name": OLD_DATA_DIR.name, "kind": "managed", "size": size,
                     "date": hub_view.iso(OLD_DATA_DIR.stat().st_mtime) or ""})
    return rows


def _fail_closed(cfg: dict):
    from .. import inventory_backends
    f = inventory_backends.fail_closed(cfg)
    return {"case": f.case, "text": f.text, "fix": f.fix} if f is not None else None


def _listener(cfg: dict):
    from .. import moonraker_takeover
    s = moonraker_takeover.state(cfg)
    out = {"on": s.on, "armed": s.armed, "port_holder": s.port_holder, "port_reason": s.port_reason, "printer_edits": s.printer_edits}
    if (cfg.get("native_moonraker") or {}).get("nfc_readers"):      # only a Hub with a tag reader's address has the switch
        out["reader_only"] = moonraker_takeover.reader_only(cfg)
    return out


def state_body(sm) -> dict:
    """The answer of `GET /api/inventory/state`; a part that cannot be read is null or empty."""
    cfg = config.load()
    known = _safe("the known values", lambda: redact.known_values(cfg), [])
    report = _safe("the import report", _report, None)
    return {
        "empty": _safe("whether the inventory is empty", lambda: _empty(sm), False),
        "demo": bool(_safe("the demo", demo.is_on, False)),
        "report": _hide(report.to_dict(), known) if report is not None else None,
        "printers_pending": _hide(_pending(report), known),
        "old_data": _safe("the old data", _old_data, []),
        "fail_closed": _safe("the fail-closed state", lambda: _fail_closed(cfg), None),
        "listener": _safe("the Klipper listener", lambda: _listener(cfg), None),
        "console": {"screens": dict(hub_view.CONSOLE_SCREENS)},
    }


async def state_get(request: Request):
    ctx = get_ctx(request)
    return JSONResponse(await run_in_threadpool(state_body, ctx.sm))


API_CLIENTS_CONSOLE = "#inventory/api-clients"     # the console screen the apps' hand-off opens to change the list


async def api_clients_get(request: Request):
    """The tools allowed to use the compatible inventory API, read-only: the apps change nothing here (D17). Names and
    roles only: the addresses are the access control and show in the console behind the setup code."""
    from .. import inventory_api_clients as clients
    try:
        got = await run_in_threadpool(clients.load)
    except (OSError, clients.ClientsError) as e:      # said, never shown as "no clients"; not 404/405, which the apps read as "no such route"
        log.debug("inventory state: cannot read the API client list", exc_info=True)
        return _err(500, "api_clients_unreadable", f"{clients.UNREADABLE} ({type(e).__name__}).")
    shown = [{"name": c.name, "role": c.role} for c in got.clients]
    return JSONResponse({"clients": shown, "count": len(shown), "console_path": API_CLIENTS_CONSOLE})


async def report_get(request: Request):
    def read():
        report = _report()
        return None if report is None else _hide(report.to_dict(), redact.known_values(config.load()))

    body = await run_in_threadpool(lambda: _safe("the import report", read, None))
    if body is None:
        return _err(404, "no_report", "There is no import report on this Hub.")
    return JSONResponse(body)


def _refusal(e: admin.Refused):
    return _err(e.status, e.code, str(e))


async def fields_get(request: Request):
    ctx = get_ctx(request)
    try:
        return JSONResponse(await run_in_threadpool(admin.fields, ctx.sm, request.path_params["entity"]))
    except admin.Refused as e:
        return _refusal(e)


async def field_set(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    p = request.path_params
    try:
        return JSONResponse(await run_in_threadpool(admin.set_field, ctx.sm, p["entity"], p["key"], body))
    except admin.Refused as e:
        return _refusal(e)


async def currency_get(request: Request):
    ctx = get_ctx(request)
    return JSONResponse({"currency": await run_in_threadpool(admin.currency, ctx.sm)})


async def currency_put(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    try:
        return JSONResponse({"currency": await run_in_threadpool(admin.set_currency, ctx.sm, body.get("currency"))})
    except admin.Refused as e:
        return _refusal(e)


async def vendor_patch(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    try:
        return JSONResponse(await run_in_threadpool(admin.update_vendor, ctx.sm, request.path_params["id"], body))
    except admin.NotFound as e:
        return _err(404, "not_found", str(e))
    except ValueError as e:
        raise BadRequest(str(e)) from None


async def _delete(request: Request, kind: str):
    ctx = get_ctx(request)
    try:
        await run_in_threadpool(admin.delete, ctx.sm, kind, request.path_params["id"])
    except admin.NotFound as e:
        return _err(404, "not_found", str(e))
    except admin.InUse as e:
        return _err(409, "in_use", str(e), used_by=e.used_by)
    return Response(status_code=204)


async def filament_delete(request: Request):
    return await _delete(request, "filament")


async def vendor_delete(request: Request):
    return await _delete(request, "vendor")


async def demo_start(request: Request):
    try:
        return JSONResponse(await run_in_threadpool(demo.start))
    except demo.NotEmpty as e:
        return _err(409, e.code, e.message)
    except (demo.NotMountable, demo.CannotTell) as e:      # not_mountable: this version cannot start it; cannot_tell_if_empty: as the console's 409
        return _err(409, e.code, e.message)


async def klipper_jobs_go_on(request: Request):
    """The command line's `inventory klipper-jobs go-on`: only the Hub's service may write what it changes."""
    from ..bridge.klipper import usage as klipper_usage

    return JSONResponse({"printers": await run_in_threadpool(klipper_usage.go_on)})


async def klipper_jobs_seen(request: Request):
    """The command line's `inventory klipper-jobs seen`."""
    from ..bridge.klipper import usage as klipper_usage

    return JSONResponse({"jobs": await run_in_threadpool(klipper_usage.seen)})


ROUTES = (      # the inventory routes `api.create_app` mounts (also listed in `WEB_ROUTES` for the web unit)
    route("GET", "/api/inventory/state", state_get),
    route("GET", "/api/inventory/api-clients", api_clients_get),
    route("GET", "/api/inventory/report", report_get),
    route("GET", "/api/inventory/fields/{entity}", fields_get),
    route("POST", "/api/inventory/fields/{entity}/{key}", field_set),
    route("GET", "/api/inventory/currency", currency_get),
    route("PUT", "/api/inventory/currency", currency_put),
    route("PATCH", "/api/vendors/{id:int}", vendor_patch),
    route("DELETE", "/api/filaments/{id:int}", filament_delete),
    route("DELETE", "/api/vendors/{id:int}", vendor_delete),
    route("POST", "/api/demo/start", demo_start),
    route("POST", "/api/inventory/klipper-jobs/go-on", klipper_jobs_go_on),
    route("POST", "/api/inventory/klipper-jobs/seen", klipper_jobs_seen),
)
