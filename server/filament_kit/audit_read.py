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
