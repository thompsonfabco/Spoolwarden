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


def may_read(user: dict | object | None, *, unlocked: bool = False) -> bool:
    """True when `user` (a dict with `role`/`role_id`, or a Principal; None: no user signed in) may read security
    events; with no user, only an unlocked Hub page may. Never raises: an error means no."""
    if user is None:
        return bool(unlocked)
    try:
        if isinstance(user, dict):
            role = str(user.get("role") or user.get("role_id") or "")
        else:
            role = str(getattr(user, "role_id", None) or getattr(user, "role", None) or "")
        if not role:
            return False
        from .enterprise import rbac
        return bool(rbac.allows(role, "enterprise.audit", rbac.RO))
    except Exception:  # noqa: BLE001 - a role that cannot be checked reads nothing
        return False


def hidden(kind) -> bool:
    return event_kinds.is_security(str(kind or ""))


def is_hidden_record(record) -> bool:
    """True when an event dict or PostgreSQL EventRecord must be hidden from callers without audit rights (F-076)."""
    if isinstance(record, dict):
        if record.get("security") is True:
            return True
        return hidden(record.get("kind"))
    if getattr(record, "security", False):
        return True
    return hidden(getattr(record, "kind", None))


def filter_records(records: list, audit) -> list:
    """Return `records` with security events removed unless `audit` grants security-event visibility (F-076)."""
    if shows_security(audit):
        return list(records)
    return [r for r in records if not is_hidden_record(r)]


def strip(res):
    """`res` (an events answer: `events` and `conditions` lists) without the security events; other values as they are."""
    if not isinstance(res, dict):
        return res
    for key in ("events", "conditions"):
        if isinstance(res.get(key), list):
            res[key] = [e for e in res[key] if not is_hidden_record(e)]
    return res


# ---------------------------------------------------------------- the store's read API asks for the decision
#
# Every read of the event store (EventStore.read, get, all_events and the _events_after they share; events.read and
# events.get; alerts_api.events_answer and newest; csv_io's activity export) leaves security events out unless the
# caller passes `audit=`: a Decision from `decide` (request handlers: it applies may_read), or a named token from
# `token` for a reader with no caller to decide for. Nothing else decides it: not the request, the thread or the
# process; a read moved to another thread or executor without `audit` hides them too.

_ISSUED = object()

# The internal readers that may read security events with no caller decision, each with its reason. A test pins every
# call of `token(...)` in the package to this list.
INTERNAL_READERS: dict[str, str] = {
    "store-bookkeeping": "the store's own dedup of a resent hand-over and its condition replay (events.py); never "
                         "returned to anyone",
    "siem-forwarder": "the SIEM pump sends every event to the configured SIEM; it answers no caller",
    "alerts-feed": "the Hub page's polled events feed reads first and strips afterwards for a caller without the "
                   "right (it checks the setup code only when a security event is in the answer)",
    "hub-report": "the Hub report (built by root, no caller) counts the security events it leaves out",
    "cli": "the command line reads the store as root or as the kit user, who can read the files anyway",
}


class Decision:
    """An audit decision for one caller: made only by `decide`."""

    __slots__ = ("allowed", "_mark")

    def __init__(self, allowed: bool, mark):
        self.allowed, self._mark = bool(allowed), mark


class Token:
    """A named internal reader of INTERNAL_READERS: made only by `token`."""

    __slots__ = ("name", "_mark")

    def __init__(self, name: str, mark):
        self.name, self._mark = name, mark


def decide(user: dict | None, *, unlocked: bool = False, module_on: bool = True) -> Decision:
    """The decision a request handler passes as `audit=`: with the Enterprise module off everything is shown (as
    before); else may_read."""
    return Decision((not module_on) or may_read(user, unlocked=unlocked), _ISSUED)


def token(name: str) -> Token:
    if name not in INTERNAL_READERS:
        raise ValueError(f"{name!r} is not a listed internal reader of security events")
    return Token(name, _ISSUED)


def shows_security(audit) -> bool:
    """Does `audit` (what a store read was given) let it return security events?"""
    if isinstance(audit, Decision):
        return audit._mark is _ISSUED and audit.allowed
    if isinstance(audit, Token):
        return audit._mark is _ISSUED and audit.name in INTERNAL_READERS
    return False
