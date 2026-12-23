"""The two things the separate web page service asks the Hub to do for it on a Hub without a sign-in: add spools, and open one.

Responsibility: taking the request of the web unit's page or connector, saving as the Hub's own page does (the Hub reads the
tag itself, keeps the save's record, and writes the history and the activity) and answering with what that client may do
next. Who may call these routes is `middleware._web_save_may`: only the web unit's own pairing, from this computer.

How to extend in 2 steps:
1. A new field of one of the two requests goes into ADD_FIELDS or OPEN_FIELDS and into `web.mcp_tools.Tools`.
2. Another action needs the owner's word first: the web unit has exactly these two."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import event_sink, save_identity
from ..inventory import save_request
from ..web import event_outbox
from ..web.errors import TapChanged
from .context import get_ctx
from .middleware import BadRequest, _err, _json, _opt, _to_response
from .router import route

ADD_FIELDS = frozenset({"items", "dry_run", "link_tag", "by", "save_id", "save_sender"})  # what an add may say
OPEN_FIELDS = frozenset({"spool", "filament", "location", "gross", "remaining", "humidity", "force", "dry_run", "nfc_id",
                         "read_at", "check_tap", "by"})  # what opening a spool may say
PAGE, CONNECTOR = "page", "connector"  # who asked the web unit, its page or a connected program


def _only(body: dict, fields: frozenset) -> dict:
    for key in body:
        if key not in fields:
            raise BadRequest(f"{key} is not a field of this request", key)
    return body


def _actor(request: Request, body: dict) -> dict:
    """The actor of the activity, as for the events the web unit hands over (`routes_alerts.events_web`)."""
    by = body.get("by")
    if by not in (PAGE, CONNECTOR):
        raise BadRequest("by must be page or connector", "by")
    return dict(event_outbox.ACTOR_PHONE) if by == PAGE else {"type": "connector", "id": str(request.state.device), "name": ""}


async def _answer(request: Request, body: dict, fields: frozenset, run, *, keyed: bool = False,
                  signed_in: bool = False) -> JSONResponse:
    """`run` as the web unit's client, or as the signed-in person it passes on. A refusal says `by_hub`, which tells it
    from one of a Hub without these routes."""
    try:
        actor = _actor(request, _only(body, fields))
        with event_sink.acting(event_sink.current_actor() if signed_in else actor):
            return JSONResponse(await run_in_threadpool(run), headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - the client must know whether to keep its save
        reply = _err(409, exc.code, str(exc)) if isinstance(exc, TapChanged) else _to_response(exc)
        state = save_request.state_after(exc) if keyed else None
        return save_request.with_fields(reply, by_hub=True, **({"save_state": state} if state else {}))


async def web_add(request: Request) -> JSONResponse:
    from ..web.mcp_tools import Tools
    ctx = get_ctx(request)
    body = save_identity.unpack(await _json(request))

    signed_in = getattr(request.state, "paired_device_id", None) is None    # a person's session, not the unit's token

    def run() -> dict:
        scope = save_identity.save_scope(request) if signed_in else save_identity.WEB_UNIT_SCOPE
        return Tools(ctx.sm).add_once(body.get("items"), _opt(body, "dry_run", bool, True), _opt(body, "link_tag", str) or None,
                                      body=body, scope=scope,
                                      history={"source": "web", "device": "web page", "read_id": None})
    return await _answer(request, body, ADD_FIELDS, run, keyed="save_id" in body, signed_in=signed_in)


async def web_open(request: Request) -> JSONResponse:
    from ..web.mcp_tools import Tools
    ctx = get_ctx(request)
    body = await _json(request)

    def run() -> dict:
        kinds = {"spool": int, "filament": int, "location": str, "gross": float, "remaining": float, "humidity": float,
                 "nfc_id": str, "read_at": float}
        return Tools(ctx.sm).open_spool(**{key: _opt(body, key, kind) for key, kind in kinds.items()},
                                        force=_opt(body, "force", bool, False), dry_run=_opt(body, "dry_run", bool, True),
                                        check_tap=_opt(body, "check_tap", bool, False))
    return await _answer(request, body, OPEN_FIELDS, run)


ROUTES = (  # what `api.create_app` mounts; also in `middleware.WEB_SAVE_ROUTES`
    route("POST", "/api/web/add", web_add),
    route("POST", "/api/web/open", web_open),
)
