"""Intake label-reading, cap, history, reader-corrections, station, and phone-web-app routes."""
from __future__ import annotations

import functools
import json
import logging

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import (
    address_texts,
    config,
    datastore_mode,
    http_body,
    intake,
    intake_history,
    inventory,
    pairing,
    reader_corrections,
    save_identity,
    setup_page,
    station_flow,
    station_requests,
    tags,
)
from ..core.constants import BodyLimit
from ..intake import CapReached, PhotoError, ReadError
from ..inventory_client import InventoryError
from ..inventory import save_request
from ..inventory.save_replay import SaveError
from ..setup_console import voice_tab
from ..spoolman import Spoolman
from ..station_client import StationUnreachable
from ..web.slots import INTAKE_DEVICE
from .context import AppContext, get_ctx
from .. import demo
from .middleware import (
    MAX_HINT,
    BadRequest,
    _authed,
    _device_name,
    _err,
    _gated,
    _json,
    _module_off,
    _opt,
    _to_response,
    keyed_response,
)
from .routes_bridge import _safe
from .routes_spools import returner
from .router import mount_routes, route

log = logging.getLogger("spoolwarden.api")

INTAKE_TOKEN = "intake_kit_token"


def _intake_web_app(cfg: dict, sm: Spoolman, claude, hosts=None) -> list:
    from .. import web_access
    from ..reader_api import Reader
    from ..web import mcp_tools, slots
    from ..web.intake import IntakeApp

    kit = slots.KitApi(token_file=config.paths().state / INTAKE_TOKEN, device=INTAKE_DEVICE, role=web_access.WEB_ROLE)
    tools = mcp_tools.Tools(sm, kit_api=kit, kit_writes=True)
    lan_cidrs = (cfg.get("web") or {}).get("lan") or []
    return [
        *IntakeApp(
            tools,
            public_url=None,
            lan_cidrs=lan_cidrs,
            claude=claude,
            kit_api=kit,
            push=False,
            host_ok=lambda request: setup_page.host_ok(request, hosts),
            host_refusal=setup_page.bad_host_text,
        ).routes(),
        *Reader(tools, sm, lan_cidrs=lan_cidrs).routes(),
    ]


def _charge(ctx: AppContext, device):
    def take():
        ticket = ctx.cap.take(device)
        return lambda: intake.refund_quietly(ctx.cap, ticket, device)

    return take


def _refund_on_outage(fn):
    try:
        return fn()
    except ReadError as e:
        if e.refund is not None and e.code in ("unreachable", "api_error"):
            e.refund()
        raise


async def intake_read(request: Request):
    ctx = get_ctx(request)
    request._body = await http_body.read_bytes(request, intake.MAX_PHOTOS * intake.MAX_PHOTO_BYTES + 256 * 1024)
    async with request.form(max_files=intake.MAX_PHOTOS, max_fields=10) as form:
        photos = []
        for i, f in enumerate(form.getlist("photo")):
            if not isinstance(f, UploadFile):
                raise BadRequest("photo must be a file upload")
            photos.append((f.filename or f"photo{i + 1}", await f.read(intake.MAX_PHOTO_BYTES + 1)))
        hint = form.get("hint") or ""
        tag = form.get("tag") or ""
    if not isinstance(hint, str) or not isinstance(tag, str):
        raise BadRequest("hint and tag must be text fields")
    images = intake.check_photos(photos)
    uid = tags.normalize_uid(tag) if tag.strip() else None
    device = request.state.device

    def run() -> dict:
        rctx = intake.read_context(config.load(), ctx.sm, ctx.station_client(), app_tag=uid is not None)
        return intake.read_labels(ctx.sm, images, hint[:MAX_HINT], uid, ctx.claude, **rctx, charge=_charge(ctx, device))

    return JSONResponse(await run_in_threadpool(_refund_on_outage, run))


async def intake_retry(request: Request):
    ctx = get_ctx(request)
    read_id = request.path_params["read_id"]
    device = request.state.device

    def run() -> dict:
        if not intake.is_kept(read_id):
            return intake.retry(read_id, ctx.sm, ctx.claude)
        return intake.retry(
            read_id,
            ctx.sm,
            ctx.claude,
            charge=_charge(ctx, device),
            orders=intake.read_context(config.load(), ctx.sm, None, app_tag=True)["orders"],
        )

    return JSONResponse(await run_in_threadpool(_refund_on_outage, run))


async def cap_take(request: Request):
    ctx = get_ctx(request)
    ticket = await run_in_threadpool(ctx.cap.take, request.state.device)
    return JSONResponse({"ok": True, "ticket": ticket})


async def cap_refund(request: Request):
    ctx = get_ctx(request)
    ticket = (await _json(request)).get("ticket")
    await run_in_threadpool(ctx.cap.refund, ticket, request.state.device)
    return JSONResponse({"ok": True})


async def intake_orders(request: Request):
    if await run_in_threadpool(pairing.role_of, request.state.device) != pairing.WEB_ROLE:
        return _err(403, "forbidden", "the order history is for the web unit only")

    def build():
        return intake.available_orders(config.load())

    return JSONResponse({"orders": await run_in_threadpool(build)})


async def intake_share_corrections(request: Request):
    from .. import share_corrections

    return JSONResponse(await run_in_threadpool(lambda: share_corrections.state(config.load())))


async def intake_add(request: Request):
    ctx = get_ctx(request)
    body = save_identity.unpack(await _json(request))
    dry = _opt(body, "dry_run", bool, True)
    uid = _opt(body, "tag", str) or None
    read_id = _opt(body, "read_id", str) or None
    device = getattr(request.state, "device", None)
    keyed = "save_id" in body

    def run() -> dict:
        scope = _save_scope(request)
        if dry:
            r = inventory.add_and_link(ctx.sm, body.get("items"), ctx.rules(), True, uid)
            more = save_request.offer(ctx.sm, scope) | save_request.notes(r)
        else:
            r = save_request.save(ctx.sm, body.get("items"), ctx.rules(), uid, save=save_request.asked(body, scope),
                                  history={"source": "phone", "device": _device_name(device), "read_id": read_id, "tag": uid})
            more = save_request.notes(r) | ({"history_id": r.history_id} if r.history_id else {})
        return {"spool_ids": r.spool_ids, "lines": r.lines, "dry": r.dry, "items": r.items, **more}

    try:
        return JSONResponse(await run_in_threadpool(run))
    except Exception as exc:  # noqa: BLE001 - the client of a save with an id must know whether to keep it
        reply = keyed_response(exc) if keyed else None
        if reply is None:
            raise
        return reply


def _save_scope(request: Request) -> str | None:
    """The sender a save of this request belongs to; None when nobody is named, who then can have no save id."""
    try:
        return save_identity.save_scope(request)
    except ValueError:
        return None


def _hist(fn):
    @_authed
    async def endpoint(request: Request):
        try:
            out = await fn(request)
        except intake_history.HistoryError as e:
            return _err(e.status, e.code, str(e))
        return out if isinstance(out, Response) else JSONResponse(out)

    return endpoint


def _ai_on() -> bool:
    return intake.reading_on(config.load())


async def history_list(request: Request):
    return await run_in_threadpool(lambda: intake_history.list_records(_ai_on()))


async def history_get(request: Request):
    return await run_in_threadpool(intake_history.get, request.path_params["hid"])


async def history_photo(request: Request):
    thumb = request.query_params.get("size") == "thumb"
    fn = intake_history.photo_thumb if thumb else intake_history.photo
    data = await run_in_threadpool(fn, request.path_params["hid"], request.path_params["n"])
    return Response(data, media_type="image/jpeg", headers=intake_history.photo_headers(data, thumb=thumb))


async def history_revise(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    device = getattr(request.state, "device", None)

    def run() -> dict:
        return intake_history.revise(
            ctx.sm,
            request.path_params["hid"],
            body.get("note"),
            body.get("item"),
            client=ctx.claude,
            ai_on=_ai_on(),
            charge=_charge(ctx, device),
        )

    if not _ai_on():
        raise intake_history.HistoryError(
            409, "ai_off", "label reading (ai_intake or local_intake) is off on this server: edit the values by hand"
        )
    return await run_in_threadpool(_refund_on_outage, run)


async def history_apply(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    device = _device_name(getattr(request.state, "device", None))
    return await run_in_threadpool(
        lambda: intake_history.apply(
            ctx.sm,
            request.path_params["hid"],
            proposal=_opt(body, "proposal", str),
            item=body.get("item"),
            values=body.get("values") if "proposal" not in body else None,
            spool_ids=body.get("spool_ids"),
            device=device,
        )
    )


async def history_undo(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    return await run_in_threadpool(intake_history.undo, ctx.sm, request.path_params["hid"], body.get("revision"))


def _corr(fn):
    @_authed
    async def endpoint(request: Request):
        try:
            return JSONResponse(await run_in_threadpool(fn, request))
        except reader_corrections.CorrectionsError as e:
            return _err(e.status, e.code, str(e), **e.extra)

    return endpoint


def corrections_list(request: Request):
    return reader_corrections.waiting(config.load())


def corrections_remove(request: Request):
    return reader_corrections.remove(config.load(), request.path_params["cid"])


def _flow(fn):
    async def endpoint(request: Request):
        try:
            return JSONResponse(await fn(request))
        except Exception as exc:  # noqa: BLE001 - what has no line for the panel is raised again
            reply = _station_refusal(exc)
            if reply is None:
                raise
            state = _station_save_state(exc) if getattr(getattr(request, "state", None), "keyed_save", False) else None
            if state is None:
                return reply
            return JSONResponse({**json.loads(reply.body), "save_state": state}, status_code=reply.status_code,
                                headers={"Cache-Control": "no-store"})

    return _authed(endpoint)


def _station_refusal(e: Exception) -> JSONResponse | None:
    """A refusal with its lines for the station's screen; None when it has none."""
    if isinstance(e, SaveError):
        status, fields = save_request.refusal(e)
        return JSONResponse({**fields, "display": station_flow.save_lines(e)}, status_code=status,
                            headers={"Cache-Control": "no-store"})
    if isinstance(e, inventory.AddFailed):
        if datastore_mode.refusal_from(e) is None:
            return None
        response = _to_response(e)
        ids = e.partial.spool_ids
        display = (station_flow.lines(f"Saved #{ids[0]}", "Check the Hub before retrying") if ids else
                   station_flow.lines("Save refused", "Check the Hub"))
        return JSONResponse({**json.loads(response.body), "display": display},
                            status_code=response.status_code, headers={"Cache-Control": "no-store"})
    if isinstance(e, station_flow.FlowError):
        return _err(e.status, e.code, str(e), display=e.display, **e.extra)
    if isinstance(e, CapReached):
        return _err(429, "daily_cap", str(e), display=station_flow.lines("Read limit reached", "use phone"))
    if isinstance(e, InventoryError):
        r = _to_response(e)
        return JSONResponse({**json.loads(r.body), "display": station_flow.lines("Inventory down", "try again")},
                            status_code=r.status_code)
    return None


def _station_save_state(e: Exception) -> str | None:
    """What the station may do with its save; a spool that is there without its tag is linked by the next press."""
    if isinstance(e, station_flow.FlowError):
        if e.code == "tag_not_linked":
            return save_request.OVER
        return save_request.state_after(e.__cause__) if e.__cause__ is not None else None
    return save_request.state_after(e)


async def station_tag(request: Request):
    ctx = get_ctx(request)

    def run() -> dict:
        reply = station_flow.tag_info(ctx.sm, request.path_params["uid"])
        if request.query_params.get("save_replay_v1") == "1" and not reply["known"]:
            reply["save_replay_v1"] = save_request.offer(ctx.sm, save_identity.station_scope(request))["save_replay_v1"]
        return reply

    return await run_in_threadpool(run)


async def station_recognize(request: Request):
    ctx = get_ctx(request)
    request._body = await http_body.read_bytes(request, intake.MAX_PHOTOS * intake.MAX_PHOTO_BYTES + 256 * 1024)
    async with request.form(max_files=intake.MAX_PHOTOS, max_fields=10) as form:
        files = form.getlist("image") or form.getlist("photo")
        photos = []
        for i, f in enumerate(files, 1):
            if not isinstance(f, UploadFile):
                raise station_flow.FlowError(400, "bad_request", "image must be a file upload", station_flow.lines("No photo", "try again"))
            photos.append((f.filename or f"station-{i}.jpg", await f.read(intake.MAX_PHOTO_BYTES + 1)))
    if not photos:
        raise station_flow.FlowError(400, "bad_request", "image must be a file upload", station_flow.lines("No photo", "try again"))
    try:
        images = intake.check_photos(photos)
    except PhotoError as e:
        raise station_flow.FlowError(400, "bad_photo", str(e), station_flow.lines("Bad photo", "try again")) from e
    return await run_in_threadpool(
        lambda: station_flow.recognize(ctx.sm, config.load(), images, ctx.claude, ctx.cap, getattr(request.state, "device", None))
    )


async def station_hello(request: Request):
    q = request.query_params
    told = {k: q.get(k) for k in ("fp", "port", "version", "plain")}
    if told["plain"]:
        told["plain"] = address_texts.clean_line(told["plain"]) or None
    device = getattr(request.state, "paired_device_id", None)
    kept, epoch = True, None
    if (device and device == getattr(request.state, "device", None)
            and getattr(request.state, "paired_device_scope", None) == "station"):
        from ..plugins.environment_monitoring.observations import record_hello
        kept, epoch = await run_in_threadpool(record_hello, device, told)
    elif any(told.values()):
        kept = await run_in_threadpool(
            pairing.record_station_hello, request.state.device, told["fp"], told["port"], told["version"], told["plain"]
        )
    if not kept:
        return _err(400, "bad_hello", "the certificate fingerprint, port or version is not valid, or this token is not a Weigh Station's")
    cfg = await run_in_threadpool(config.load)
    reply = {"ok": True, "voice": await run_in_threadpool(voice_tab.hello_voice, cfg)}
    if epoch:
        reply["environment"] = {"epoch": epoch}
    return JSONResponse(reply)


async def station_pair_request(request: Request):
    body = await _json(request)
    try:
        out = await run_in_threadpool(
            station_requests.ask,
            body.get("request_id"),
            body.get("commit"),
            body.get("name"),
            request.client.host if request.client else "",
        )
    except station_requests.RequestError as e:
        return _err(e.status, e.code, str(e))
    log.info("station pairing requested from %s", _safe(request.client.host if request.client else "?"))
    return JSONResponse(out, status_code=202)


async def station_pair_reveal(request: Request):
    body = await _json(request)
    try:
        out = await run_in_threadpool(station_requests.reveal, request.path_params["request_id"], body.get("secret"))
    except station_requests.RequestError as e:
        return _err(e.status, e.code, str(e))
    return JSONResponse(out)


async def station_pair_poll(request: Request):
    status, body = await run_in_threadpool(station_requests.poll, request.path_params["request_id"])
    return JSONResponse(body, status_code=status)


async def station_save(request: Request):
    ctx = get_ctx(request)
    body = save_identity.unpack(await _json(request))
    request.state.keyed_save = "save_id" in body

    def run() -> dict:
        keyed = save_request.asked(body, save_identity.station_scope(request))
        return station_flow.save(ctx.sm, ctx.rules(), body, returner=functools.partial(returner, ctx), keyed=keyed)

    return await run_in_threadpool(run)


async def station_return(request: Request):
    ctx = get_ctx(request)
    body = await _json(request)
    return await run_in_threadpool(
        lambda: station_flow.return_spool(ctx.sm, ctx.rules(), body, returner=functools.partial(returner, ctx))
    )


async def station_telemetry(request: Request):
    """Accept only explicitly provisioned metrics from an authenticated station."""
    from ..telemetry_ingress import IngressConflict, IngressDenied, IngressLimited

    device = getattr(request.state, "paired_device_id", None)
    if getattr(request.state, "paired_device_scope", None) != "station" or not device:
        return _err(403, "forbidden", "a paired station token is required")
    if demo.is_on():
        return _err(409, "demo_active", "station measurements are unavailable in demo mode")
    ingress = get_ctx(request).station_ingress
    if ingress is None:
        return _module_off("station")
    body = await _json(request, cap=BodyLimit.SMALL_JSON)
    try:
        count = await run_in_threadpool(ingress.record, device, body)
    except IngressDenied:
        return _err(403, "forbidden", "station metric is not provisioned")
    except IngressLimited:
        return _err(429, "rate_limited", "station measurements are arriving too frequently")
    except IngressConflict as e:
        return _err(409, e.code, "the report does not match the enrolled sensor")
    except (ValueError, TypeError, KeyError):
        raise BadRequest("invalid station measurements") from None
    return JSONResponse({"accepted": count})


async def station_state(request: Request):
    ctx = get_ctx(request)
    client = await run_in_threadpool(ctx.station_client)
    if client is None:
        return _module_off("station")
    try:
        return JSONResponse(await run_in_threadpool(client.state))
    except StationUnreachable as e:
        log.warning("station: %s", e)
        return _err(503, "station_unreachable", "the intake station is not reachable")


_GATED_SPECS = (
    route("POST", "/api/intake/read", intake_read, body_limit=BodyLimit.UPLOAD_LARGE),
    route("POST", "/api/intake/retry/{read_id}", intake_retry),
    route("POST", "/api/intake/cap/take", cap_take),
    route("POST", "/api/intake/cap/refund", cap_refund),
    route("GET", "/api/intake/orders", intake_orders),
)

_DIRECT_SPECS = (
    route("POST", "/api/intake/add", intake_add),
    route("GET", "/api/intake/share-corrections", intake_share_corrections),
    route("GET", "/api/station", station_state),
    route("GET", "/api/station/hello", station_hello),
    route("POST", "/api/station/telemetry", station_telemetry, body_limit=BodyLimit.SMALL_JSON),
    route("POST", "/api/station/pair-request", station_pair_request, auth_policy="public"),
    route("GET", "/api/station/pair-request/{request_id}", station_pair_poll, auth_policy="public"),
    route("POST", "/api/station/pair-request/{request_id}/reveal", station_pair_reveal, auth_policy="public"),
)


def intake_routes(ctx: AppContext) -> list[Route]:
    """Build Starlette routes for intake, history, corrections, station, and phone web app."""
    intake_mod = "ai_intake" if "ai_intake" in ctx.on or "local_intake" not in ctx.on else "local_intake"
    return [
        *_gated(mount_routes(_GATED_SPECS), intake_mod, ctx.on),
        *mount_routes(_DIRECT_SPECS),
        Route("/api/intake/history", _hist(history_list)),
        Route("/api/intake/history/{hid}", _hist(history_get)),
        Route("/api/intake/history/{hid}/photos/{n:int}", _hist(history_photo)),
        Route("/api/intake/history/{hid}/revise", _hist(history_revise), methods=["POST"]),
        Route("/api/intake/history/{hid}/apply", _hist(history_apply), methods=["POST"]),
        Route("/api/intake/history/{hid}/undo", _hist(history_undo), methods=["POST"]),
        Route("/api/label-reader/corrections", _corr(corrections_list)),
        Route("/api/label-reader/corrections/{cid}/remove", _corr(corrections_remove), methods=["POST"]),
        Route("/api/station/tag/{uid}", _flow(station_tag)),
        Route("/api/station/recognize", _flow(station_recognize), methods=["POST"]),
        Route("/api/station/save", _flow(station_save), methods=["POST"]),
        Route("/api/station/return", _flow(station_return), methods=["POST"]),
        *_intake_web_app(ctx.cfg, ctx.sm, ctx.claude, (ctx.setup or {}).get("hosts")),
    ]
