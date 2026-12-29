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


def may_read(user: dict | object | None, *, unlocked: bool = False, tx=None) -> bool:
    """True when `user` (a dict with `role`/`role_id`, or a Principal; None: no user signed in) may read security
    events; with no user, only an unlocked Hub page may. `tx`: the transaction a custom role is read in, for a process
    that may not open the Hub's. Never raises: an error means no."""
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
        return bool(rbac.allows(role, "enterprise.audit", rbac.RO, tx=tx))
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
#
# With the Enterprise module on, a Decision carries the caller's verified context (`caller`, a Caller): the store's
# feed reads open that context in the database (ctx.begin_user, begin_service_account, begin_setup_code or
# begin_device) for every read, so the database's views decide too (v_auditor.event at auditor level, else
# v_self.event). The service's own task contexts are only for the named internal readers and for a request that has
# no verified caller at all.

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
    "backup-row": "the Checks row of a failed backup reads the backup results, and of a restore only its time; "
                  "nothing of the restore's event is shown",
}


CALLER_KINDS = ("user", "service_account", "setup_code", "device")


class Caller:
    """The verified context a request's feed reads open: `kind` of CALLER_KINDS and its proof (the raw session token,
    the raw `fka_` token with the client address, the setup-code grant, or the device kind's policy key). Kept in the
    request's own memory for that request; every read verifies it again in the database."""

    __slots__ = ("kind", "proof", "ip")

    def __init__(self, kind: str, proof: str, ip: str | None = None):
        if kind not in CALLER_KINDS:
            raise ValueError(f"{kind!r} is not a caller kind")
        self.kind, self.proof, self.ip = kind, str(proof or ""), ip

    def __repr__(self) -> str:                  # the proof is a secret: never in a log line
        return f"Caller({self.kind!r})"


def caller(kind: str, proof: str | None, ip: str | None = None) -> Caller | None:
    """A Caller, or None when there is no proof to open it with."""
    if not isinstance(proof, str) or not proof:
        return None
    return Caller(kind, proof, ip)


class Decision:
    """An audit decision for one caller: made only by `decide`."""

    __slots__ = ("allowed", "_mark", "caller")

    def __init__(self, allowed: bool, mark, caller: Caller | None = None):
        self.allowed, self._mark = bool(allowed), mark
        self.caller = caller if isinstance(caller, Caller) else None


class Token:
    """A named internal reader of INTERNAL_READERS: made only by `token`."""

    __slots__ = ("name", "_mark")

    def __init__(self, name: str, mark):
        self.name, self._mark = name, mark


def still_on(module_on: bool) -> bool:
    """`module_on`, or the settings say off and the switch off is not finished: the events read are still the
    database's, so who may read the security ones is decided as with Enterprise on."""
    if module_on:
        return True
    from . import datastore_mode
    from .events.sink import handover_open
    return datastore_mode.read_mode().mode == datastore_mode.LEGACY_SPLIT and handover_open()


def decide(user: dict | None, *, unlocked: bool = False, module_on: bool = True,
           caller: Caller | None = None) -> Decision:
    """The decision a request handler passes as `audit=`: with the Enterprise module off everything is shown (as
    before, once the switch off is finished: `still_on`); else may_read, and the store reads in `caller`'s verified
    context."""
    if not still_on(module_on):
        return Decision(True, _ISSUED)
    return Decision(may_read(user, unlocked=unlocked), _ISSUED, caller)


def caller_of(audit) -> Caller | None:
    """The verified caller a store read was given with its decision (None: a token, or no caller)."""
    if isinstance(audit, Decision) and audit._mark is _ISSUED:
        return audit.caller
    return None


def hub_caller(request) -> Caller | None:
    """The Hub page request's verified caller: the signed-in user's session, else this request's setup-code grant
    (the page unlocked with the code); None when it has neither."""
    state = getattr(request, "state", None)
    if state is None:
        return None
    if getattr(state, "enterprise_user", None) is not None:
        from .enterprise import sessions
        return caller("user", (sessions.session_token(request.cookies) or ""))
    from .setup_page import _CLIENT         # the client key the grant was issued to (the guard sets it)
    return caller("setup_code", getattr(state, "setup_code_grant_ref", None), _CLIENT.get())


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
