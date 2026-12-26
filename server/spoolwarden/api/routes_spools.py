"""Pairing, spool, filament, vendor, storage, and CSV import/export routes."""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import functools
import logging
import math

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import alerts_api, audit_read, config, csv_io, inventory, pairing, storage, storage_api
from ..bridge import registry
from ..core.constants import BodyLimit
from ..spool_reuse import known_reused
from .context import AppContext, get_ctx
from .middleware import (
    _AUDIT_EVENT_PREFIXES,
    MAX_IMPORT_BYTES,
    BadRequest,
    _can_read_audit,
    _err,
    _feed_caller,
    _json,
    _opt,
    log_refused,
)
from .router import route
from .routes_core import _number

log = logging.getLogger("spoolwarden.api")


def _ent_auth(on) -> bool:
    """Enterprise audit scope applies: the startup module set, or the database mode per request."""
    from .. import enterprise
    return enterprise.auth_enabled(on="enterprise" in on)


async def pair(request: Request):
    code = (await _json(request)).get("code")
    try:
        token = await run_in_threadpool(pairing.redeem_code, code)
    except pairing.CodeSpent as e:
        log_refused(request, "a spent pairing code")
        return _err(401, "code_expired", str(e))
    except pairing.PairingError as e:
        log_refused(request, "a pairing code")
        return _err(401, "unauthorized", str(e))
    dev_id = await run_in_threadpool(pairing.check, token)
    role = await run_in_threadpool(pairing.role_of, dev_id) if dev_id else None
    return JSONResponse({"token": token, "role": role})


async def unpair(request: Request):
    # Only native token authentication sets this ID. A provider's display identity is not a pairing.
    device = getattr(request.state, "paired_device_id", None)
    if not device:
        log.info("unpair result=not-a-paired-device")
        return JSONResponse({"revoked": False, "error": "not_a_paired_device"}, status_code=409)
    revoked = await run_in_threadpool(pairing.revoke, device)
    log.info("unpair device_id=%s result=%s", device, "ok" if revoked else "already-gone")
    return JSONResponse({"revoked": True})


async def tag_lookup(request: Request):
    ctx = get_ctx(request)
    return JSONResponse({"spool": await run_in_threadpool(inventory.by_tag, ctx.sm, request.path_params["uid"])})


async def spool_link(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    tag = body.get("tag")
    if not isinstance(tag, str) or not tag.strip():
        raise BadRequest("tag is required")
    kw = dict(
        gross=_opt(body, "gross", float),
        location=_opt(body, "location", str),
        force=_opt(body, "force", bool, False),
        dry=_opt(body, "dry_run", bool, True),
        humidity=_opt(body, "humidity", float),
        remaining=_opt(body, "remaining", float),
    )
    spool = await run_in_threadpool(
        lambda: inventory.open_spool(ctx.sm, request.path_params["id"], tag, ctx.rules(), **kw)
    )
    out: dict = {"spool": spool}
    if not kw["dry"] and isinstance(spool, dict) and spool.get("event_id") is not None:
        out["event_id"] = spool["event_id"]
    return JSONResponse(out)


async def spool_update(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    out = await run_in_threadpool(
        functools.partial(
            inventory.edit_spool,
            ctx.sm,
            request.path_params["id"],
            gross=_opt(body, "gross", float),
            remaining=_opt(body, "remaining", float),
            location=_opt(body, "location", str),
            empty=_opt(body, "empty", bool, False),
            dry=_opt(body, "dry_run", bool, True),
            rules=ctx.rules(),
            home=_opt(body, "home", str),
            auto_location=_opt(body, "auto_location", bool, False),
        )
    )
    return JSONResponse(out)


def returner(ctx: AppContext, spool_id: int, *, grams: float | None = None, dry: bool = False, gross: float | None = None) -> dict:
    """Return a spool to storage, clearing its Klipper slot if applicable."""
    spool = inventory_provider(ctx.sm).get_spool(spool_id)
    where = inventory.view_context().slot_of(spool.get("location")) or {}
    p = registry.load().get(where.get("printer_id") or "")
    kf = getattr(ctx.printers, "klipper", None) if p is not None and p.family == "klipper" else None
    if kf is not None:
        return kf.return_spool(ctx.sm, p.serial, spool_id, grams=grams, rules=ctx.rules(), dry=dry, gross=gross)
    out = inventory.return_spool(ctx.sm, spool_id, grams=grams, rules=ctx.rules(), dry=dry, gross=gross)
    if p is not None and p.family == "klipper":
        log.warning(
            "return: spool %s was in a slot of Klipper printer %s, which cannot be told (the Klipper family is "
            "not running); only the Hub's record changed",
            spool_id,
            p.serial,
        )
        out["printer_notified"] = False
    return out


async def spool_return(request: Request):
    ctx = get_ctx(request)
    sid = request.path_params["id"]
    if not sid.isdecimal():
        return _err(404, "not_found", f"no spool {sid}")
    out = await run_in_threadpool(returner, ctx, int(sid))
    return JSONResponse({**out, "location": out["view"]["location"] or None})


async def spool_get(request: Request):
    ctx = get_ctx(request)
    from .. import labels
    from ..inventory_port import inventory_provider
    def read():
        cfg = config.load()
        authority = labels._generation(cfg)
        spool = inventory_provider(ctx.sm).get_spool(request.path_params["id"])
        if labels._generation(None) != authority or getattr(spool, "authority", authority) != authority:
            return _err(409, "changed_since", "Inventory generation changed.")
        if getattr(request, "query_params", {}).get("label") == "number" and known_reused(spool, strict=True):
            return _err(404, "number_reused", labels.TEXT_NUMBER_REUSED.format(number=spool["id"]))
        return JSONResponse({"spool": spool, "view": inventory.spool_view(spool),
                             "label_ref": labels.reference(authority, "s", spool["id"], spool.get("registered"))})
    return await run_in_threadpool(read)


async def spool_search(request: Request):
    ctx = get_ctx(request)
    q = request.query_params.get("q", "")
    sealed = request.query_params.get("sealed", "").lower() in ("1", "true", "yes")
    flt = request.query_params.get("filter", "")
    offset, limit = inventory.page_args(request.query_params)

    def build() -> list[dict]:
        try:
            return inventory.listing(ctx.sm, q, sealed, flt)
        except inventory.FilterError as e:
            raise BadRequest(str(e), "filter") from None

    rows = await run_in_threadpool(build)
    rows, paging = inventory.page(rows, offset, limit)
    return JSONResponse({"spools": rows, **paging, "filters": inventory.filter_names()})


async def filament_list(request: Request):
    ctx = get_ctx(request)
    q = request.query_params.get("q", "")
    offset, limit = inventory.page_args(request.query_params)
    rows = await run_in_threadpool(inventory.filaments, ctx.sm, q)
    rows, paging = inventory.page(rows, offset, limit)
    return JSONResponse({"filaments": rows, **paging})


async def vendor_list(request: Request):
    ctx = get_ctx(request)
    return JSONResponse({"vendors": await run_in_threadpool(inventory.vendors, ctx.sm)})


async def locations(request: Request):
    ctx = get_ctx(request)
    return JSONResponse(
        {"locations": await run_in_threadpool(lambda: inventory.known_locations(ctx.sm, [x.name for x in storage.current().locations]))}
    )


async def storage_list(request: Request):
    ctx = get_ctx(request)
    return JSONResponse(await run_in_threadpool(storage_api.current_view, ctx.sm, storage.current()))


async def storage_use(request: Request):
    return JSONResponse(await run_in_threadpool(alerts_api.storage_view))


async def export_csv(request: Request):
    ctx = get_ctx(request)
    set_name = request.path_params["set"]
    q = request.query_params
    days = _number(q, "days", float)
    if days is not None and (not math.isfinite(days) or days <= 0):
        raise BadRequest("days must be positive", "days")
    printer = (q.get("printer") or "").strip() or None
    kw: dict = {"printer": printer, "sm": ctx.sm, "printers_mgr": ctx.printers}
    if days is not None:
        kw["days"] = days
    if set_name == "activity" and _ent_auth(ctx.on):
        if not await run_in_threadpool(_can_read_audit, request):
            kw["exclude_prefixes"] = _AUDIT_EVENT_PREFIXES
    try:
        kw["audit"] = audit_read.decide(
            getattr(request.state, "user", None),
            module_on=_ent_auth(ctx.on),
            caller=await run_in_threadpool(_feed_caller, request),
        )
        data = await run_in_threadpool(functools.partial(csv_io.export_csv, set_name, **kw))
    except csv_io.CsvError as e:
        return _err(e.status, e.code, str(e))
    return Response(
        data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{set_name}.csv"'},
    )


async def _import_csv(request: Request, kind: str):
    ctx = get_ctx(request)
    raw_bytes = bytearray()
    async for chunk in request.stream():
        if len(raw_bytes) + len(chunk) > MAX_IMPORT_BYTES:
            return _err(413, "too_large", "the CSV file is larger than the Hub takes (5 MB at most)")
        raw_bytes.extend(chunk)
    try:
        raw_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadRequest("the CSV file must be UTF-8 text") from None
    dry_run = request.query_params.get("dry_run", "1").lower() not in ("0", "false", "no")
    again = request.query_params.get("again", "").lower() in ("1", "true", "yes")
    from_cli = kind == "spools" and request.query_params.get("client") == "cli"   # `import spools`, which handed it over
    try:
        if kind == "spools":
            res = await run_in_threadpool(
                functools.partial(csv_io.import_spools, ctx.sm, raw_text, dry_run=dry_run, rules=ctx.rules(),
                                  import_id=request.query_params.get("import_id"), again=again,
                                  hint="csv_again_cli" if from_cli else "csv_again_api")
            )
        else:
            res = await run_in_threadpool(
                functools.partial(csv_io.import_locations, raw_text, dry_run=dry_run, sm=ctx.sm)
            )
    except Exception as e:
        if from_cli:    # the command prints what went wrong and what to do, so the Hub words both
            from .. import history_cli
            told = await run_in_threadpool(history_cli.import_refusal, raw_text, e, again)
            if told is not None:
                what, fix, doc = told
                return _err(409, "import_failed", what, fix=fix, **doc)
        if not isinstance(e, csv_io.CsvError):
            raise
        return _err(e.status, e.code, str(e))
    return JSONResponse(res)


async def import_spools_route(request: Request):
    return await _import_csv(request, "spools")


async def import_locations_route(request: Request):
    return await _import_csv(request, "locations")


ROUTES = (
    route("POST", "/api/pair", pair, auth_policy="public"),
    route("DELETE", "/api/pair", unpair),
    route("GET", "/api/tags/{uid}", tag_lookup),
    route("GET", "/api/spools", spool_search),
    route("GET", "/api/filaments", filament_list),
    route("GET", "/api/vendors", vendor_list),
    route("POST", "/api/spools/{id:int}/link", spool_link),
    route("POST", "/api/spools/{id}/return", spool_return),
    route("GET", "/api/spools/{id:int}", spool_get),
    route("PATCH", "/api/spools/{id:int}", spool_update),
    route("GET", "/api/locations", locations),
    route("GET", "/api/storage", storage_list),
    route("GET", "/api/storage-use", storage_use),
    route("GET", "/api/export/{set}.csv", export_csv),
    route("POST", "/api/import/spools", import_spools_route, body_limit=BodyLimit.UPLOAD_LARGE),
    route("POST", "/api/import/locations", import_locations_route, body_limit=BodyLimit.UPLOAD_LARGE),
)
