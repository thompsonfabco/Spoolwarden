"""The Hub log line of a refused (403) or unavailable (503) Setup request.

Callers without a sign-in cause these lines, so a line holds only words of the product (the route as declared and a reason
from a fixed list), and the number of lines and the memory behind them are bounded. It does not decide any refusal.

How to extend in 2 steps:
1. Add a code that a 403 or 503 answers with to `REASONS` (or its fixed sentence to `_SENTENCES`).
2. Call `log_refusal(request, response)` where the route answers; give `reason` when the answer is no JSON.
A database mode refusal (`log_datastore_refusal`) and a path the path check refuses (`log_path_refusal`) have their own
line, bounded in the same way.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Match

from .. import datastore_mode
from .proxy import BAD_HOST, HOME_ONLY, bad_host_text

log = logging.getLogger(__name__)  # where the Hub log lines of refused Setup requests go

WINDOW_S = 60.0  # at most one line for a route and reason in this time
MAX_KEPT = 1024  # routes and reasons counted at once; the rest share one line
UNKNOWN_ROUTE = "unknown route"  # a request that no declared route handled
_OTHER = ("other routes", "refused")  # the shared line when MAX_KEPT is reached

_SENTENCES = {  # fixed sentences that refuse without a code
    HOME_ONLY: "outside_home_network",
    BAD_HOST: "wrong_host",
    bad_host_text(): "wrong_host",
    "bad origin": "wrong_origin",
    "insufficient permission": "insufficient_permission",
}
REASONS = frozenset(_SENTENCES.values()) | {  # every reason a line can show
    "refused", "unavailable", "setup_code", datastore_mode.REFUSAL_CODE,
    "account_disabled", "account_locked", "admin_ip_denied", "admins_local_only", "ent_db_unavailable",
    "factor_not_applicable", "forbidden", "helper_unavailable", "invalid_credentials", "invalid_origin",
    "mfa_enroll_required", "mfa_handled_by_idp", "mfa_required", "module_off", "outside_network", "outside_network_tls",
    "password_change_required", "phr_enroll_required", "policy_changed", "provider_unknown", "schema_incompatible",
    "step_up_required", "step_up_unavailable", "temporarily_unavailable", "write_refused",
}


class RefusalLines:
    """Which refusals are written: one for a (route, reason) in WINDOW_S, and how many were left out since."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # the Setup routes and the phone web app's threads count here
        self._kept: dict[tuple[str, str], list] = {}  # (route, reason) -> [time of its last line, left out since]

    def take(self, key: tuple[str, str]) -> tuple[tuple[str, str], int] | None:
        """(what to write, how many were left out before it), or None when this one is only counted."""
        now = time.monotonic()
        with self._lock:
            if key not in self._kept and len(self._kept) >= MAX_KEPT:
                self._drop_old(now)
                if len(self._kept) >= MAX_KEPT:
                    key = _OTHER
            entry = self._kept.get(key)
            if entry is not None and now - entry[0] < WINDOW_S:
                entry[1] += 1
                return None
            self._kept[key] = [now, 0]
            return key, entry[1] if entry is not None else 0

    def _drop_old(self, now: float) -> None:
        """Make room: what was left out of a dropped line is told with the shared one."""
        old = [k for k, (at, _left) in self._kept.items() if now - at >= WINDOW_S and k != _OTHER]
        left = sum(self._kept.pop(k)[1] for k in old)
        if left:
            self._kept.setdefault(_OTHER, [now - WINDOW_S, 0])[1] += left


_LINES = RefusalLines()  # one count for the process, whichever Setup page object answers
_DATASTORE_LINES = RefusalLines()  # the same for database mode refusals: (where, reason) in place of (route, reason)
_PATH_LINES = RefusalLines()  # the same for paths refused by the path check: one key for all of them


def _declared(routes, scope) -> list:
    """The declared routes with this request's endpoint, those in mounted groups too."""
    found = []
    for route in routes:
        if getattr(route, "endpoint", None) == scope["endpoint"]:
            found.append(route)
        else:
            found += _declared(getattr(route, "routes", None) or (), scope)
    return found


def _route_and_method(scope) -> tuple[str, str]:
    """The path pattern and method as the product declares them; never text of the request."""
    router = scope.get("router")
    found = _declared(router.routes, scope) if router is not None and scope.get("endpoint") is not None else []
    if len(found) > 1:      # one handler behind several paths: the one that the router took
        found = [r for r in found if r.matches(scope)[0] == Match.FULL] or found
    if not found:
        return UNKNOWN_ROUTE, "-"
    methods = getattr(found[0], "methods", None) or ()
    return found[0].path, next((m for m in methods if m == scope["method"]), "-")


def _reason(response: Response) -> str:
    """The reason in the answer when the fixed list has it, else a general word for the status."""
    answer = json.loads(response.body) if isinstance(response, JSONResponse) else None
    if isinstance(answer, dict):
        for word in (answer.get("code"), answer.get("error")):
            if isinstance(word, str):
                word = _SENTENCES.get(word, word)
                if word in REASONS:
                    return word
        if answer.get("field") == "code":
            return "setup_code"
    return "refused" if response.status_code == 403 else "unavailable"


def log_datastore_refusal(where: str, refused: datastore_mode.DatastoreRefused) -> None:
    """Write or count a database mode refusal. Requests without a sign-in cause it too, once each, for as long as the
    mode lasts. `where`: fixed words for the part of the Hub that answers, in front of the line."""
    taken = _DATASTORE_LINES.take((where, refused.reason))
    if taken is not None:
        log.warning("%sdatastore refusal: %s (%s)%s", where, refused.reason, refused.detail, _left_out(taken[1]))


def log_path_refusal() -> None:
    """Write or count a path that the path check refused. No text of the request is in the line."""
    taken = _PATH_LINES.take(("path check", "control_character"))
    if taken is not None:
        log.warning("refused a path with a control character: status=404%s", _left_out(taken[1]))


def _left_out(count: int) -> str:
    """The end of a line that stands for `count` unwritten ones."""
    return f" ({count} more left out since the last line)" if count else ""


def log_refusal(request: Request, response: Response, reason: str = "") -> None:
    """Write or count a 403 or 503 answer of a Setup route. `reason`: of REASONS, for an answer that is no JSON."""
    if response.status_code not in (403, 503):
        return
    route, method = _route_and_method(request.scope)
    taken = _LINES.take((route, reason if reason in REASONS else _reason(response)))
    if taken is None:
        return
    (route, reason), left_out = taken
    log.warning("setup: refused %s %s: status=%d reason=%s%s", method, route, response.status_code, reason,
                _left_out(left_out))
