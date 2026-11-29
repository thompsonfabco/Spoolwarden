"""Who may read the security events (event_kinds.is_security) that the event routes return: one decision and one filter
for every route that answers with events (the kit API, the Hub page's activity and alerts feeds, the phone web app).

With the Enterprise module on, a caller reads them only with the audit right: a signed-in user or service account
whose role holds `enterprise.audit` read, or, with no user, the Hub page unlocked with the setup code. Every other
caller (a paired device's token, the phone web app's unit, an anonymous caller on the network, a user without the
right) gets the answer without them, whatever the toggles say (F-076; F-117: the `siem.*` kinds too, from the same
classification). With the module off nothing is hidden, as before; each route checks that itself.
"""
from __future__ import annotations

from . import event_kinds


def may_read(user: dict | None, *, unlocked: bool = False) -> bool:
    """True when `user` (a dict with `role`; None: no user signed in) may read security events; with no user, only an
    unlocked Hub page may. Never raises: an error means no."""
    if user is None:
        return bool(unlocked)
    try:
        from .enterprise import rbac
        return bool(rbac.allows(str(user.get("role") or ""), "enterprise.audit", rbac.RO))
    except Exception:  # noqa: BLE001 - a role that cannot be checked reads nothing
        return False


def hidden(kind) -> bool:
    return event_kinds.is_security(str(kind or ""))


def strip(res):
    """`res` (an events answer: `events` and `conditions` lists) without the security events; other values as they are."""
    if not isinstance(res, dict):
        return res
    for key in ("events", "conditions"):
        if isinstance(res.get(key), list):
            res[key] = [e for e in res[key] if not hidden((e or {}).get("kind") if isinstance(e, dict) else None)]
    return res


# ---------------------------------------------------------------- the store's read API asks for the decision
#
# Inside an HTTP request of the Hub (RequestScope, installed on the Hub's app) the event store's read functions
# (EventStore.read, get, all_events and the _events_after they share) leave security events out, unless the handler
# reads inside `reading(decision)` with a Decision that only `decide` hands out (it applies may_read). So a route added
# later that reads the store, directly or through any helper, cannot return security events without an explicit audit
# decision. Outside requests (the SIEM forwarder's thread, the command line, scheduled jobs) nothing is left out.
# `system()` lets a request read everything without a caller decision: only the SIEM forwarder (it sends, never
# answers) and the Hub page's polled alerts feed (it decides afterwards and strips) use it; a test holds that list.

import contextlib as _contextlib
import contextvars as _contextvars

_ALL, _NONE = "all", "none"
_MODE: _contextvars.ContextVar = _contextvars.ContextVar("audit_read_mode", default=_ALL)
_ISSUED = object()


class Decision:
    """An audit decision for one request: made only by `decide`."""

    __slots__ = ("allowed", "_mark")

    def __init__(self, allowed: bool, mark):
        self.allowed, self._mark = bool(allowed), mark


def decide(user: dict | None, *, unlocked: bool = False, module_on: bool = True) -> Decision:
    """The decision `reading` takes: with the Enterprise module off everything is shown (as before); else may_read."""
    return Decision((not module_on) or may_read(user, unlocked=unlocked), _ISSUED)


@_contextlib.contextmanager
def reading(decision: Decision):
    """Store reads inside see security events when `decision` (from `decide`) allows them."""
    ok = isinstance(decision, Decision) and decision._mark is _ISSUED and decision.allowed
    tok = _MODE.set(_ALL if ok else _NONE)
    try:
        yield ok
    finally:
        _MODE.reset(tok)


@_contextlib.contextmanager
def system():
    """For the reads listed in the module notes only (they never answer a caller with what they read)."""
    tok = _MODE.set(_ALL)
    try:
        yield
    finally:
        _MODE.reset(tok)


def store_shows(kind) -> bool:
    """The store's read functions: may this read return an event of `kind`?"""
    return _MODE.get() == _ALL or not hidden(kind)


class RequestScope:
    """ASGI middleware of the Hub's app: every HTTP request starts with security events left out of store reads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        tok = _MODE.set(_NONE)
        try:
            return await self.app(scope, receive, send)
        finally:
            _MODE.reset(tok)
