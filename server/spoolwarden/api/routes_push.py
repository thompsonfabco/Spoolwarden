"""The web unit's push subscriptions in ENTERPRISE_PG (`push_subscriptions.HubSubscriptions`).

Responsibility: the one writer of the phones' subscriptions when they live in PostgreSQL. Only the web unit's own
pairing may call these routes (`middleware.WEB_ONLY_PATHS`; `_device_kind` again here). In HOME and LEGACY_SPLIT they
answer 404 `not_here`: the web unit keeps `push.xml` itself there.

Who reaches which subscription. A call the web unit makes for a person on its page carries `session`: that person's
own session token (None on a page without sign-in), as `/api/auth/approver` carries the approval sign-in's. The Hub
verifies it itself (`enterprise.sessions.validate_session`); no user id from the body is trusted. With sign-in on, a
person call without a valid token is refused (403 `session_expired`: a 401 would end the unit's pairing), and `add`, `preferences`, `remove` and `subs` reach only that
person's rows (`owner_user_id`); a new subscription records them as owner. Without sign-in every row is reached, as
today. `add`, `preferences` and a phone's own `remove` also need the endpoint and its keys. A call without `session` is the web unit's own
sender (`subs`, `remove` of dead endpoints, `recipients`, `confirmed`, `digest`): it serves every phone and opens the
sealed endpoints and keys for it, so these routes are the web unit's alone."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import moved_store
from ..web.errors import UnknownSubscription
from .middleware import _device_kind, _err, _json
from .router import route

PREFIX = "/api/push/web/"  # every route of this file
NOT_HERE = "Push subscriptions are kept by the web unit in this mode."  # the 404 outside ENTERPRISE_PG
MAX_ENDPOINTS = 32  # endpoints one remove may name (the cap is 10 phones)
PERSON_ONLY = frozenset({"_add", "_preferences"})  # works that are always made for a person on the page
EXPIRED = "Your sign-in has ended. Sign in again."  # the refusal of a person call without a valid session


class _SignedOut(Exception):
    """A person call with sign-in on and no valid session token."""


class _Unpaired(Exception):
    """The web unit's pairing was removed after the route's first check."""


def _still_allowed(device: str, person: str | None, token):
    """The check made again inside each write transaction (T05-3): the web unit is still paired and, for a person
    call, the session still belongs to that person. A pairing removed or a session ended before this read refuses
    the change, and nothing is written. The pairing row is then held (FOR SHARE) until the write commits, so an
    unpairing waits for it; the session row is read, not held: a sign-out that commits after this read and before
    the write's commit does not stop that one write (the plan's level: read again inside the write)."""
    def check(tx) -> None:
        from .. import pairing
        if not pairing.web_unit_in(tx, device):
            raise _Unpaired()
        if person is not None:
            from ..enterprise import sessions
            sess = sessions.validate_session(token, touch=False, tx=tx)
            if str((sess or {}).get("user_id") or "") != person:
                raise _SignedOut()
    return check


def _person(body: dict) -> str | None:
    """The verified user id a person call is for; None without sign-in. _SignedOut when sign-in is on and the token
    is missing or no longer valid."""
    from .middleware import _auth_on
    if not _auth_on():
        return None
    token = body.get("session")
    if not isinstance(token, str) or not token or len(token) > 512:
        raise _SignedOut()
    from ..enterprise import sessions
    sess = sessions.validate_session(token, touch=False)
    user_id = (sess or {}).get("user_id")
    if user_id is None or not str(user_id):
        raise _SignedOut()
    return str(user_id)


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
    if "subscription" in body:                  # a phone taking itself off: its endpoint and its keys
        store.unsubscribe(_info(body))
        return {"ok": True}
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
            if "session" not in body and work.__name__ in PERSON_ONLY:
                raise ValueError("session is required: this change is made for a person")
            person = _person(body) if "session" in body else None
            check = _still_allowed(device, person, body.get("session"))
            return work(push_subscriptions.HubSubscriptions(actor=f"user:{person}" if person else f"device:{device}",
                                                            person=person, check=check), body)

        try:
            out = await run_in_threadpool(run)
        except _SignedOut:
            return _err(403, "session_expired", EXPIRED)
        except _Unpaired:
            return _err(403, "forbidden", "this route is for the web unit only")
        except UnknownSubscription as e:
            return _err(400, e.code, str(e))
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
