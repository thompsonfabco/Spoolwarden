"""Slot mapping, manual mapping, auto-slot, slot load/unload/clear, and usage routes."""
from __future__ import annotations

import logging
import math
import re

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import demo, inventory, storage
from ..bridge import auto_slot, family, loading, mapping, pending, registry, usage
from ..bridge.connection import DEVELOPER_MODE_REASON, UnknownPrinter
from .context import get_ctx
from .middleware import BadRequest, _err, _json, _opt
from .router import route

log = logging.getLogger("spoolwarden.api")

LABEL = re.compile(r"[A-Za-z0-9-]{1,16}")
MAX_DAYS = 366.0


class _Refused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _safe(v) -> str:
    s = str(v)
    return s if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", s) else "<invalid>"


def _known(serial: str) -> registry.Printer:
    p = registry.load().get(serial)
    if p is None:
        raise UnknownPrinter(serial)
    return p


def _klipper_of(printers, serial: str):
    p = registry.load().get(serial)
    if p is None or p.family != "klipper":
        return None
    kf = getattr(printers, "klipper", None)
    if kf is None:
        raise family.ModuleOff("klipper")
    return kf


def _extension_method(printers, serial: str, operation: str):
    """Find a contributed operation without ever falling through to Bambu."""
    p = _known(serial)
    if p.family in ("bambu", "klipper"):
        return None
    if not isinstance(printers, family.Printers):
        raise family.ModuleOff(p.family)
    provider = printers.extension_provider(p.family)
    method = getattr(provider, operation, None)
    if not callable(method):
        raise family.NotSupported(f"this printer family does not support {operation}")
    if operation in ("load", "unload", "clear"):
        from ..plugins.print_management import control_gate

        def guarded(*args, **kwargs):
            with control_gate.acquire_printer(serial, f"extension_{operation}"):
                return method(*args, **kwargs)

        return guarded
    return method


def _builtin_only(serial: str) -> None:
    p = _known(serial)
    if p.family not in ("bambu", "klipper"):
        raise family.NotSupported("this operation is not available for this printer family")


def _bambu_only(serial: str) -> None:
    p = registry.load().get(serial)
    if p is not None and p.family != "bambu":
        raise family.NotSupported(
            "slot mapping is for Bambu printers; a Klipper printer's slots are its tools or lanes"
        )


def _label_of(request: Request) -> str:
    label = request.path_params["label"]
    if not LABEL.fullmatch(label):
        raise loading.NotFound(f"no slot {label!r}")
    return label


def _not_cert_changed(printers, serial: str) -> None:
    if printers.state(serial) == "cert_changed":
        raise mapping.CertChanged(serial)


def _not_mapping(mapper: mapping.Mapper, serial: str) -> None:
    if mapper.in_progress(serial):
        raise mapping.AlreadyRunning(serial)


def _sealed() -> str:
    return storage.current().sealed_location().name


def _audit(what: str, device, result: str, **fields) -> None:
    extra = " ".join(f"{k}={_safe(v)}" for k, v in fields.items())
    log.info("%s device_id=%s %s result=%s", what, device, extra, result)


def _audited(what: str, device, fn, **fields):
    result = "ok"
    try:
        return fn()
    except Exception as e:
        result = type(e).__name__
        raise
    finally:
        _audit(what, device, result, **fields)


def _manual_call(what: str, fn, write: bool = True):
    from ..bridge import manual

    async def handler(request: Request):
        ctx = get_ctx(request)
        serial = request.path_params["id"]
        body = await _json(request) if request.method == "POST" else {}

        def run():
            _builtin_only(serial)
            kf = _klipper_of(ctx.printers, serial)
            session = kf.manual if kf is not None else ctx.mapper.manual
            return fn(session, serial, body)

        try:
            out = await run_in_threadpool(run)
        except manual.ManualError as e:
            return _err(e.status, e.code, str(e))
        if write:
            await run_in_threadpool(_audit, f"manual map {what}", request.state.device, "ok", serial=serial)
        return JSONResponse(out)

    return handler


async def map_start(request: Request):
    ctx = get_ctx(request)
    demo.stop()
    serial = request.path_params["id"]
    await run_in_threadpool(_bambu_only, serial)
    job = await run_in_threadpool(
        _audited, "slot mapping", request.state.device, lambda: ctx.mapper.start(serial), serial=serial
    )
    return JSONResponse({"job_id": job}, status_code=202)


async def map_stop(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]
    await run_in_threadpool(_known, serial)         # a printer that is not there is 404, not an ok
    await run_in_threadpool(_bambu_only, serial)
    await run_in_threadpool(
        _audited,
        "slot mapping stopped",
        request.state.device,
        lambda: ctx.mapper.abort(serial, pending=False),
        serial=serial,
    )
    return JSONResponse({"ok": True})


async def map_get(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]

    def build() -> dict:
        _known(serial)
        _bambu_only(serial)
        return ctx.mapper.view(serial)

    return JSONResponse(await run_in_threadpool(build))


async def map_report(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]

    def build() -> dict:
        _known(serial)
        _bambu_only(serial)
        r = ctx.mapper.report(serial)
        return {"name": r["name"], "xml": r["xml"], "live": r.get("live", True), "saved_until": r.get("saved_until")}

    return JSONResponse(await run_in_threadpool(build))


async def auto_load(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]
    body = await _json(request)
    spool_id = body.get("spool_id")
    if not isinstance(spool_id, int) or isinstance(spool_id, bool):
        raise BadRequest("spool_id must be a whole number", "spool_id")
    dry = _opt(body, "dry_run", bool, True)

    def run() -> dict:
        _builtin_only(serial)
        if _klipper_of(ctx.printers, serial) is None:
            if isinstance(ctx.printers, family.Printers) and ctx.printers.bambu is None:
                raise family.ModuleOff("printers")
            _not_cert_changed(ctx.printers, serial)
            _not_mapping(ctx.mapper, serial)
        return auto_slot.default_store().start(ctx.printers, ctx.sm, serial, spool_id, dry=dry)

    return JSONResponse(
        await run_in_threadpool(_audited, "auto load", request.state.device, run, serial=serial, spool=spool_id, dry_run=dry)
    )


def _refuse_slot_write(printers, serial: str, e: loading.SlotWriteFailed) -> _Refused:
    if printers.state(serial) == "needs_developer_mode" or DEVELOPER_MODE_REASON.search(str(e)):
        return _Refused(
            "needs_developer_mode",
            f"{e}; turn on Developer Mode (LAN-only mode) on the printer and retry",
        )
    return _Refused("write_refused", str(e))


async def auto_choose(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]
    slot = (await _json(request)).get("slot")
    if not isinstance(slot, str) or not slot.strip():
        raise BadRequest("slot is required", "slot")
    if auto_slot.is_reserved_label(slot):
        return _err(400, "invalid_slot", "'auto' is a reserved slot label")

    def run() -> dict:
        _builtin_only(serial)
        if _klipper_of(ctx.printers, serial) is None:
            if isinstance(ctx.printers, family.Printers) and ctx.printers.bambu is None:
                raise family.ModuleOff("printers")
            _not_cert_changed(ctx.printers, serial)
            _not_mapping(ctx.mapper, serial)
        try:
            return auto_slot.default_store().choose(ctx.printers, ctx.sm, serial, slot.strip())
        except loading.SlotWriteFailed as e:
            raise _refuse_slot_write(ctx.printers, serial, e) from e

    try:
        r = await run_in_threadpool(_audited, "auto choose", request.state.device, run, serial=serial, slot=slot.strip())
    except _Refused as e:
        return _err(409, e.code, e.message)
    return JSONResponse(r)


async def auto_cancel(request: Request):
    serial = request.path_params["id"]

    def run() -> dict:
        _builtin_only(serial)
        return auto_slot.default_store().cancel(serial)

    return JSONResponse(await run_in_threadpool(_audited, "auto cancel", request.state.device, run, serial=serial))


async def slot_load(request: Request):
    ctx = get_ctx(request)
    if auto_slot.is_reserved_label(request.path_params["label"]):
        return _err(400, "invalid_slot", "'auto' is a reserved slot label")
    serial, label = request.path_params["id"], _label_of(request)
    body = await _json(request)
    spool_id = body.get("spool_id")
    if not isinstance(spool_id, int) or isinstance(spool_id, bool):
        raise BadRequest("spool_id must be a whole number")
    dry = _opt(body, "dry_run", bool, True)

    def run() -> dict:
        from ..plugins.print_management import control_gate

        with control_gate.acquire_printer(serial, "load"):
            extension = _extension_method(ctx.printers, serial, "load")
            if extension is not None:
                return extension(ctx.sm, serial, label, spool_id, dry, sealed_location=_sealed())
            kf = _klipper_of(ctx.printers, serial)
            if kf is not None:
                r = auto_slot.load_named_klipper(kf, ctx.sm, serial, label, spool_id, dry, sealed_location=_sealed())
                return {**r, "confirmed": r.get("confirmed") if dry else bool(r.get("confirmed"))}
            _not_cert_changed(ctx.printers, serial)
            _not_mapping(ctx.mapper, serial)
            try:
                r = pending.load_or_wait(ctx.printers, ctx.sm, serial, label, spool_id, dry, sealed_location=_sealed())
            except loading.SlotWriteFailed as e:
                raise _refuse_slot_write(ctx.printers, serial, e) from e
            return {**r, "confirmed": bool(r.get("confirmed"))}

    try:
        r = await run_in_threadpool(
            _audited, "slot load", request.state.device, run, serial=serial, slot=label, spool=spool_id, dry_run=dry
        )
    except _Refused as e:
        return _err(409, e.code, e.message)
    return JSONResponse(r)


async def slot_unload(request: Request):
    ctx = get_ctx(request)
    if auto_slot.is_reserved_label(request.path_params["label"]):
        return _err(400, "invalid_slot", "'auto' is a reserved slot label")
    serial, label = request.path_params["id"], _label_of(request)
    dry = _opt(await _json(request), "dry_run", bool, True)

    def run() -> dict:
        from ..plugins.print_management import control_gate

        with control_gate.acquire_printer(serial, "unload"):
            extension = _extension_method(ctx.printers, serial, "unload")
            if extension is not None:
                return extension(ctx.sm, serial, label, dry, sealed_location=_sealed())
            kf = _klipper_of(ctx.printers, serial)
            if kf is not None:
                r = {**kf.unload(ctx.sm, serial, label, dry, sealed_location=_sealed()), "waiting_ended": False}
            else:
                _not_mapping(ctx.mapper, serial)
                r = pending.unload(ctx.printers, ctx.sm, serial, label, dry, sealed_location=_sealed())
            first = next((m for m in r["moved_back"] if m["id"] == r["spool"].get("id")), None)
            return {**r, "location": first["location"] if first else r["spool"].get("location")}

    return JSONResponse(
        await run_in_threadpool(_audited, "slot unload", request.state.device, run, serial=serial, slot=label, dry_run=dry)
    )


async def slot_clear(request: Request):
    ctx = get_ctx(request)
    if auto_slot.is_reserved_label(request.path_params["label"]):
        return _err(400, "invalid_slot", "'auto' is a reserved slot label")
    serial, label = request.path_params["id"], _label_of(request)
    dry = _opt(await _json(request), "dry_run", bool, True)

    def run() -> dict:
        from ..plugins.print_management import control_gate

        with control_gate.acquire_printer(serial, "clear"):
            extension = _extension_method(ctx.printers, serial, "clear")
            if extension is not None:
                return extension(ctx.sm, serial, label, dry, sealed_location=_sealed())
            kf = _klipper_of(ctx.printers, serial)
            if kf is not None:
                return kf.clear(ctx.sm, serial, label, dry, sealed_location=_sealed())
            _not_mapping(ctx.mapper, serial)
            return pending.clear_slot(ctx.printers, ctx.sm, serial, label, dry, sealed_location=_sealed())

    return JSONResponse(
        await run_in_threadpool(_audited, "slot clear", request.state.device, run, serial=serial, slot=label, dry_run=dry)
    )


async def usage_list(request: Request):
    ctx = get_ctx(request)
    serial = request.path_params["id"]
    by = request.query_params.get("by") or None
    if by is not None and by != "month":
        raise BadRequest("by must be 'month'", "by")
    default_days = MAX_DAYS if by == "month" else usage.UNDO_DAYS
    try:
        days = float(request.query_params.get("days", str(default_days)))
    except ValueError:
        raise BadRequest("days must be a number") from None
    if not math.isfinite(days) or not 0 <= days <= MAX_DAYS:
        raise BadRequest(f"days must be between 0 and {MAX_DAYS:g}")

    def build() -> dict:
        extension = _extension_method(ctx.printers, serial, "usage")
        if extension is not None:
            got = extension(serial, days)
        else:
            kf = _klipper_of(ctx.printers, serial)
            got = (kf.usage(serial, days, evidence=by is None) if kf is not None        # evidence: to name the spools
                   else usage.entries(serial, days, evidence=True))
        return {"months": usage.by_month(got)} if by == "month" else {"entries": inventory.with_spools(got, ctx.sm)}

    return JSONResponse(await run_in_threadpool(build))


async def usage_undo(request: Request):
    ctx = get_ctx(request)
    entry_id = request.path_params["entry_id"]
    if family.is_klipper_entry(entry_id):
        raise family.RecordedByMoonraker(entry_id)
    e = await run_in_threadpool(
        _audited, "usage undo", request.state.device, lambda: usage.undo(entry_id, ctx.sm, require_origin=True), entry=entry_id
    )
    return JSONResponse({"entry": e})


async def usage_settle(request: Request):
    """{taken_off, attempt}: the owner's word on a deduction nobody can judge."""
    ctx = get_ctx(request)
    entry_id = request.path_params["entry_id"]
    body = await _json(request)
    taken_off, attempt = body.get("taken_off"), body.get("attempt")
    if not isinstance(taken_off, bool):
        raise BadRequest("taken_off must be true or false", "taken_off")
    if type(attempt) is not int:
        raise BadRequest("attempt must be the entry's attempt", "attempt")
    e = await run_in_threadpool(
        _audited, "usage settle", request.state.device, lambda: usage.settle_entry(entry_id, taken_off, attempt, ctx.sm),
        entry=entry_id, taken_off=taken_off
    )
    return JSONResponse({"entry": e})


_MANUAL_ROUTES = (
    ("start", "POST", lambda mm, s, b: mm.start(s)),
    ("", "GET", lambda mm, s, b: mm.view(s)),
    ("confirm", "POST", lambda mm, s, b: mm.confirm(s, b.get("session"), b.get("position"), b.get("reported"), b.get("nozzle"), b.get("by_hand") is True)),
    ("skip", "POST", lambda mm, s, b: mm.skip(s, b.get("session"), b.get("position"))),
    ("stop", "POST", lambda mm, s, b: mm.stop(s, b.get("session"))),
    ("offer", "POST", lambda mm, s, b: mm.answer_offer(s, b.get("share") is True)),
)

ROUTES = (
    route("POST", "/api/printers/{id}/map", map_start),
    route("GET", "/api/printers/{id}/map", map_get),
    route("POST", "/api/printers/{id}/map/stop", map_stop),
    *(
        route(
            method,
            "/api/printers/{id}/manual-map" + (f"/{name}" if name else ""),
            _manual_call(name or "view", fn, write=method == "POST"),
        )
        for name, method, fn in _MANUAL_ROUTES
    ),
    route("POST", "/api/printers/{id}/report", map_report),
    route("POST", "/api/printers/{id}/slots/auto/load", auto_load),
    route("POST", "/api/printers/{id}/auto/choose", auto_choose),
    route("POST", "/api/printers/{id}/auto/cancel", auto_cancel),
    route("POST", "/api/printers/{id}/slots/{label}/load", slot_load),
    route("POST", "/api/printers/{id}/slots/{label}/unload", slot_unload),
    route("POST", "/api/printers/{id}/slots/{label}/clear", slot_clear),
    route("GET", "/api/printers/{id}/usage", usage_list),
    route("POST", "/api/usage/{entry_id}/undo", usage_undo),
    route("POST", "/api/usage/{entry_id}/settle", usage_settle),
)
