"""The web unit's push subscriptions in ENTERPRISE_PG (`push_subscriptions.HubSubscriptions`).

Responsibility: the one writer of the phones' subscriptions when they live in PostgreSQL. Only the web unit's own
pairing may call these routes (`middleware.WEB_ONLY_PATHS`; `_device_kind` again here). In HOME and LEGACY_SPLIT they
answer 404 `not_here`: the web unit keeps `push.xml` itself there.

Who reaches which subscription: a phone's subscription is reached by holding it. `add` and `preferences` need the
endpoint and its keys, `remove` the endpoint (an unguessable address only that browser has); none of them answers
another subscription. `subs`, `recipients`, `confirmed` and `digest` serve the web unit's own sender (alerts to every
phone): they open the sealed endpoints and keys for it, so they are the web unit's alone. The table has no owner
column, so a subscription is not bound to a signed-in person."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import moved_store
from .middleware import _device_kind, _err, _json
from .router import route

PREFIX = "/api/push/web/"  # every route of this file
NOT_HERE = "Push subscriptions are kept by the web unit in this mode."  # the 404 outside ENTERPRISE_PG
MAX_ENDPOINTS = 32  # endpoints one remove may name (the cap is 10 phones)


def _info(body: dict, key: str = "subscription") -> dict:
    from ..web import push
    return push.check_subscription(body.get(key))


def _keys(value) -> dict:
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k] for k in ("p256dh", "auth")):
        raise ValueError("subscription has no keys")
    return {"p256dh": value["p256dh"], "auth": value["auth"]}


def _endpoint(value) -> str:
    from ..web import push
    if not push.endpoint_ok(value):
        raise ValueError("unsupported push service")
    return value


def _add(store, body: dict) -> dict:
    info = _info(body)
    info["lang"] = body.get("lang") if isinstance(body.get("lang"), str) else None
    store.add(info)
    return {"ok": True}


def _preferences(store, body: dict) -> dict:
    updates = body.get("updates") or {}
    if not isinstance(updates, dict):
        raise ValueError("updates must be an object")
    return store.preferences(_info(body), {k: updates[k] for k in ("schedule", "action", "fingerprint") if k in updates})


def _remove(store, body: dict) -> dict:
    eps = body.get("endpoints")
    if not isinstance(eps, list) or len(eps) > MAX_ENDPOINTS or not all(isinstance(e, str) for e in eps):
        raise ValueError(f"endpoints must be a list of at most {MAX_ENDPOINTS} addresses")
    store.remove(*eps)
    return {"ok": True}


def _subs(store, body: dict) -> dict:
    return {"subs": store.subs()}


def _recipients(store, body: dict) -> dict:
    event, targets = body.get("event"), body.get("targets")
    if not isinstance(event, dict) or not isinstance(event.get("id"), int):
        raise ValueError("event must be an event with an id")
    if targets is not None and not isinstance(targets, dict):
        raise ValueError("targets must be an object")
    selected, receipts = store.recipients(event, notify=body.get("notify") is not False, targets=targets)
    return {"selected": selected, "receipts": {ep: list(r) for ep, r in receipts.items()}}


def _confirmed(store, body: dict) -> dict:
    receipt = body.get("receipt")
    if (not isinstance(receipt, list) or len(receipt) != 2 or not isinstance(receipt[0], str)
            or not isinstance(receipt[1], dict) or not isinstance(receipt[1].get("id"), int)):
        raise ValueError("receipt must be [reference, entry]")
    store.confirmed(_endpoint(body.get("endpoint")), _keys(body.get("keys")), (receipt[0], receipt[1]))
    return {"ok": True}


def _digest(store, body: dict) -> dict:
    count = body.get("count")
    if type(count) is not int or count < 0:
        raise ValueError("count must be 0 or more")
    store.delivered_digest(_endpoint(body.get("endpoint")), _keys(body.get("keys")), count)
    return {"ok": True}


def _handler(work):
    async def handle(request: Request) -> JSONResponse:
        device = getattr(request.state, "device", None)
        if not device or await run_in_threadpool(_device_kind, device, "web") != "web":
            return _err(403, "forbidden", "this route is for the web unit only")
        body = await _json(request)

        def run():
            if not moved_store.in_database("O16"):    # MIGRATING and RECOVERY_REQUIRED raise their refusal
                return None
            from .. import push_subscriptions
            return work(push_subscriptions.HubSubscriptions(actor=f"device:{device}"), body)

        try:
            out = await run_in_threadpool(run)
        except ValueError as e:
            return _err(400, "invalid", str(e))
        if out is None:
            return _err(404, "not_here", NOT_HERE)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    handle.__name__ = f"push_{work.__name__.strip('_')}"
    return handle


ROUTES = (  # also in middleware.WEB_ROUTES and WEB_ONLY_PATHS, and in rbac.route_permission
    route("POST", PREFIX + "add", _handler(_add)),
    route("POST", PREFIX + "preferences", _handler(_preferences)),
    route("POST", PREFIX + "remove", _handler(_remove)),
    route("POST", PREFIX + "subs", _handler(_subs)),
    route("POST", PREFIX + "recipients", _handler(_recipients)),
    route("POST", PREFIX + "confirmed", _handler(_confirmed)),
    route("POST", PREFIX + "digest", _handler(_digest)),
)
