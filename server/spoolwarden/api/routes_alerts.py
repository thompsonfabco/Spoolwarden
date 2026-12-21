"""Events, alerts, undo, and low-spool routes."""
from __future__ import annotations

import functools
import math
from datetime import datetime, timedelta, timezone

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import alerts_api, audit_read, event_kinds, events, http_body, undo
from ..core.constants import BodyLimit
from .context import get_ctx
from .middleware import (
    BadRequest,
    _err,
    _feed_caller,
    _is_cli_device,
    _is_intake_device,
    _json,
    _security_alerts_denied,
)
from .router import route
from .routes_core import _number


def _ent_auth(on) -> bool:
    """Enterprise audit scope applies: the startup module set, or the database mode per request."""
    from .. import enterprise
    return enterprise.auth_enabled(on="enterprise" in on)


async def events_get(request: Request):
    ctx = get_ctx(request)
    q = request.query_params
    since, since_at = _number(q, "since"), q.get("since_at") or None
    if since is not None and since_at:
        raise BadRequest("give since or since_at, not both")
    if since is not None and since < 0:
        raise BadRequest("since must be 0 or more", "since")
    newest = _number(q, "newest")
    if newest is not None and (newest < 1 or newest > 1000):
        raise BadRequest("newest must be between 1 and 1000", "newest")
    wait_val = _number(q, "wait", float) or 0
    if math.isnan(wait_val) or wait_val < 0:    # NaN and a negative wait mean no waiting, as an absent one does
        wait_val = 0
    if newest is not None and (since is not None or since_at or wait_val > 0):
        raise BadRequest("give newest without since, since_at or wait")
    if since_at:
        try:
            since_at = alerts_api.parse_time(since_at)
        except ValueError as e:
            raise BadRequest(str(e), "since_at") from None
    client = (q.get("client") or "").strip()[:80]
    callers = [f"device:{request.state.device}"] + ([f"client:{client}"] if client else [])
    activity = q.get("activity", "").lower() in ("1", "true", "yes")
    subject = (q.get("subject") or "").strip() or None
    actor = (q.get("actor") or "").strip() or None
    decision = audit_read.decide(
        getattr(request.state, "user", None),
        module_on=_ent_auth(ctx.on),   # the mode can force it
        caller=await run_in_threadpool(_feed_caller, request),
    )
    out = await run_in_threadpool(
        functools.partial(
            alerts_api.events_answer,
            since=since,
            since_at=since_at,
            wait=wait_val,
            kinds=q.get("kinds") or None,
            limit=_number(q, "limit") or events.LIMIT_DEFAULT,
            alert=q.get("alert", "").lower() in ("1", "true", "yes"),
            callers=callers,
            activity=activity,
            subject=subject,
            actor=actor,
            audit=decision,
            **({"newest": newest} if newest is not None else {}),
        )
    )
    if not decision.allowed:
        audit_read.strip(out)
    return JSONResponse(out)


EVENT_FUTURE_SLACK = timedelta(minutes=5)    # how far ahead of the Hub's clock a handed-over event may be dated


async def events_web(request: Request):
    body = await _json(request)
    items = body.get("events")
    if not isinstance(items, list) or len(items) > 500:
        raise BadRequest("events must be a list of at most 500 events", "events")
    device = request.state.device
    fallback = "device" if await run_in_threadpool(_is_intake_device, device) else "connector"
    batch = []
    for index, it in enumerate(items):
        kind_of = str(it.get("kind", "")) if isinstance(it, dict) else ""
        if not (kind_of.startswith("spool.") or kind_of in event_kinds.WEB_HANDOVER_SECURITY_KINDS):
            raise BadRequest("the web unit may hand over spool.* events and its own denials only", "events")
        at = it.get("at")
        when = datetime.fromisoformat(alerts_api.parse_time(at).replace("Z", "+00:00")) if at else None
        if when is not None and when > datetime.now(timezone.utc) + EVENT_FUTURE_SLACK:
            # "event N of M" is how the web unit's sender finds the one item to set aside
            raise BadRequest(f"event {index + 1} of {len(items)}: its time is more than 5 minutes ahead of the Hub's "
                             "clock", "events")
        actor = it.get("actor") if isinstance(it.get("actor"), dict) else {}
        if kind_of in event_kinds.WEB_HANDOVER_SECURITY_KINDS:
            data = {k: v for k, v in (it.get("data") or {}).items() if k != "user"} if isinstance(it.get("data"), dict) else {}
            if actor.get("name") or actor.get("id"):
                data["user"] = str(actor.get("name") or actor.get("id"))[:64]
            batch.append((kind_of, it.get("subject") or {"type": "hub"}, {"type": "device", "id": str(device), "name": "web unit"}, data, when))
            continue
        kind = actor.get("type") if actor.get("type") in ("device", "connector") else fallback
        batch.append((
            it["kind"],
            it.get("subject") or {"type": "spool"},
            {"type": kind, "id": str(actor.get("id") or device), "name": str(actor.get("name") or "")},
            it.get("data") or {},
            when,
        ))
    written = await run_in_threadpool(
        events.write_many,
        [{"kind": k, "subject": sub, "actor": act, "data": data, "now": at} for k, sub, act, data, at in batch],
    )
    return JSONResponse({"ok": True, "ids": written})


CLI_FUTURE_SLACK = timedelta(minutes=5)      # how far ahead of the Hub's clock a handed-over event may be dated (D432)
_CLI_ACTOR_NAMES = {"cli": "command line", "page": "command line (Hub page job)", "hub": "command line (scheduled)"}    # what the log shows as the origin


async def events_cli(request: Request):
    """The command line, run as the service user, hands over the events of its changes; the Hub records them under its
    own paired device and names the command line as the origin. Only the command line's own pairing may call it, and only
    the kinds of `event_kinds.CLI_HANDOVER_KINDS` pass (all or none, like the web unit's hand-over)."""
    body = await _json(request)
    items = body.get("events")
    if not isinstance(items, list) or len(items) > 500:
        raise BadRequest("events must be a list of at most 500 events", "events")
    device = request.state.device
    if not await run_in_threadpool(_is_cli_device, device):
        return _err(403, "forbidden", "this route is for the command line only")
    batch = []
    for it in items:
        if not isinstance(it, dict) or str(it.get("kind", "")) not in event_kinds.CLI_HANDOVER_KINDS:
            raise BadRequest("the command line may hand over printer, device, record and catalog events only", "events")
        at = it.get("at")
        when = datetime.fromisoformat(alerts_api.parse_time(at).replace("Z", "+00:00")) if at else None
        if when is not None and when > datetime.now(timezone.utc) + CLI_FUTURE_SLACK:
            raise BadRequest("an event may not be dated more than 5 minutes ahead", "at")
        origin = it.get("actor") if isinstance(it.get("actor"), dict) else {}
        batch.append({"kind": it["kind"], "subject": it.get("subject") or {"type": "hub"},
                      "actor": {"type": "device", "id": str(device), "name": _CLI_ACTOR_NAMES.get(origin.get("type"), "command line")},
                      "data": it.get("data") or {}, "now": when})
    written = await run_in_threadpool(events.write_many, batch)
    return JSONResponse({"ok": True, "ids": written})


async def event_undo(request: Request):
    ctx = get_ctx(request)
    try:
        event_id = int(request.path_params["id"])
    except (TypeError, ValueError):
        return _err(404, "not_found", "no such event")
    try:
        res = await run_in_threadpool(undo.undo_event, event_id, ctx.sm)
    except undo.EventNotFound as e:
        return _err(404, "not_found", str(e) or "no such event")
    except undo.UndoError as e:
        return _err(409, e.code, e.message)
    return JSONResponse(res)


async def alerts_get(request: Request):
    return JSONResponse(await run_in_threadpool(alerts_api.alerts_view, hub=False))


async def alerts_patch(request: Request):
    body = await _json(request)
    denied = await run_in_threadpool(_security_alerts_denied, request, body)
    if denied is not None:
        return denied
    try:
        return JSONResponse(await run_in_threadpool(alerts_api.save, body, hub=False))
    except alerts_api.AlertsRefused as e:
        return JSONResponse({"error": "invalid", "message": str(e), "field": e.field}, 400)


async def alerts_test(request: Request):
    body = await http_body.read_json_any(request, http_body.SMALL_JSON_CAP, default={})
    client = str(body.get("client") or "").strip()[:80] if isinstance(body, dict) else ""
    caller = f"client:{client}" if client else f"device:{request.state.device}"
    return JSONResponse({"ok": True, "test": await run_in_threadpool(alerts_api.queue_test, caller)})


async def spools_low(request: Request):
    ctx = get_ctx(request)
    return JSONResponse(await run_in_threadpool(alerts_api.low_view, ctx.sm))


ROUTES = (
    route("GET", "/api/events", events_get),
    route("POST", "/api/events/web", events_web),
    route("POST", "/api/events/cli", events_cli),
    route("POST", "/api/events/{id}/undo", event_undo),
    route("GET", "/api/alerts", alerts_get),
    route("PATCH", "/api/alerts", alerts_patch),
    route("POST", "/api/alerts/test", alerts_test, body_limit=http_body.SMALL_JSON_CAP),
    route("GET", "/api/spools/low", spools_low),
)
