"""The Weigh Station's fingerprint and the tag sources' pins for the web unit in ENTERPRISE_PG (D466.1): the web unit's
database role reads neither, so it asks the Hub. Only the web unit's own pairing may call these routes
(`middleware.WEB_ONLY_PATHS`; `_device_kind` again here). In HOME and LEGACY_SPLIT they answer 404 `not_here`: the web
unit reads the files itself there. The web unit only keeps a pin on first use; it never replaces or drops one. A pin is
of a tag source ("tag") or of a label reader ("reader", read by the web unit's photo upload)."""
from __future__ import annotations

import re

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import moved_store, station_client
from .middleware import _device_kind, _err, _json
from .router import route

PREFIX = station_client.HUB_PATH  # every route of this file
NOT_HERE = "The web unit reads the station pairing itself in this mode."  # the 404 outside ENTERPRISE_PG
PIN_KINDS = ("tag", "reader")  # the kinds of pin the web unit reads and keeps
MAX_KEY = 300  # characters of a pin's address
FINGERPRINT = re.compile(r"[0-9A-Fa-f:]{32,128}")  # a certificate fingerprint as a pin holds it


def _info(body: dict, device: str) -> dict:
    from .. import pairing
    try:
        return {"station": pairing.station_info()}
    except pairing.AmbiguousStation as e:
        return {"ambiguous": str(e)}


def _key(body: dict) -> tuple[str, str]:
    kind, key = body.get("kind"), body.get("key")
    if kind not in PIN_KINDS or not isinstance(key, str) or not 0 < len(key) <= MAX_KEY:
        raise ValueError("kind must be tag or reader and key its address")
    return kind, key


def _pin(body: dict, device: str) -> dict:
    return {"fingerprint": station_client.pin_get(*_key(body))}


def _pin_first(body: dict, device: str) -> dict:
    (kind, key), fingerprint = _key(body), body.get("fingerprint")
    if not isinstance(fingerprint, str) or not FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("fingerprint is not a certificate fingerprint")
    # first use only; the web unit's pairing is read again in the write that keeps the pin
    return {"fingerprint": station_client.pin_keep(kind, key, fingerprint, device=device)}


def _handler(work):
    async def handle(request: Request) -> JSONResponse:
        device = getattr(request.state, "device", None)
        if not device or await run_in_threadpool(_device_kind, device, "web") != "web":
            return _err(403, "forbidden", "this route is for the web unit only")
        body = await _json(request)

        def run():
            if not moved_store.in_database("C21"):    # MIGRATING and RECOVERY_REQUIRED raise their refusal
                return None
            return work(body, device)

        try:
            out = await run_in_threadpool(run)
        except station_client.NotAWebUnit:
            return _err(403, "forbidden", "this route is for the web unit only")
        except ValueError as e:
            return _err(400, "invalid", str(e))
        if out is None:
            return _err(404, "not_here", NOT_HERE)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    handle.__name__ = f"web_station_{work.__name__.strip('_')}"
    return handle


ROUTES = (  # also in middleware.WEB_ROUTES and WEB_ONLY_PATHS, and in rbac.route_permission
    route("POST", PREFIX + "info", _handler(_info)),
    route("POST", PREFIX + "pin", _handler(_pin)),
    route("POST", PREFIX + "pin_first", _handler(_pin_first)),
)
