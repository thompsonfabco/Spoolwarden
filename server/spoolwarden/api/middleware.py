"""Request body guards, error mapping, auth/RBAC/step-up enforcement, and scope matchers."""
from __future__ import annotations

import functools
import ipaddress
import json
import logging
import math
import re
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import audit_read, config, datastore_mode, datastore_status, demo, event_kinds, event_sink, http_body, modules, pairing, security_limits
from ..bridge import auto_slot, camera, family, loading, mapping, usage
from ..bridge.connection import PrinterOffline, UnknownPrinter
from ..bridge.slottest import NoStatus, PrinterBusy
from ..core.constants import BodyLimit
from ..core.hooks import DefaultAuthProvider, DefaultAuthorizationProvider, get_providers
from ..enterprise.store.errors import UNCONFIRMED_CODE
from ..intake import CapReached, PhotoError, ReadError, RefundRefused
from ..inventory import AddFailed, NotCheckedOut, TagConflict
from ..profiles.errors import ProfileError
from ..spoolman import SpoolmanError
from ..web.slots import CLI_DEVICE, INTAKE_DEVICE

log = logging.getLogger("spoolwarden.api")

MAX_HINT = 2000
APK_TYPE = "application/vnd.android.package-archive"
OFFLINE = "the printer is offline; check that it is on and on the network"
CERT_CHANGED = camera.CERT_CHANGED
MAX_IMPORT_BYTES = 5 * 1024 * 1024
_UNSET = object()
# the inventory's own 404 sentence ("No spool with ID 999 found."): the kind and id of the record it does not have
_NOT_FOUND_RE = re.compile(r"No ([a-z_]+) with ID (\d+) found\.?")


class BadRequest(ValueError):
    """A refusal of the request; ``field`` names the body key when it is about that one field."""

    def __init__(self, message: str = "", field: str | None = None):
        super().__init__(message)
        self.field = field


def _err(status: int, error: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": error, "message": message, **extra}, status_code=status)


def _peer(request) -> str:
    """The caller's address for a log line: an IP address, or "?" when the peer is none (never raw header text)."""
    host = getattr(getattr(request, "client", None), "host", "") or ""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return "?"


def log_refused(request, what: str) -> None:
    """One warning in the Hub's log for a refused pairing code or token: what was refused and from where (never the
    code or the token)."""
    log.warning("refused %s from %s on %s %s", what, _peer(request), getattr(request, "method", "?"),
                getattr(getattr(request, "url", None), "path", "?"))


def _http_error(e: HTTPException) -> JSONResponse:
    code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "bad_request")
    log.debug("http error status=%d code=%s", e.status_code, code)
    return _err(e.status_code, code, str(e.detail))


def _db_unavailable_message(exc: BaseException | None = None) -> str:
    from ..station.page import catalogue_text

    if _rights_refused(exc):
        from ..enterprise.store import refused
        return refused.sign_in_words()
    return catalogue_text(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    )


def _rights_refused(exc: BaseException | None) -> bool:
    try:
        from ..enterprise.store.errors import rights_refused
    except ImportError:
        return False
    return rights_refused(exc)


def _db_unavailable_response(exc: BaseException | None = None) -> JSONResponse:
    """503 `ent_db_unavailable`, with the reason, the mode and the action when the Hub settings are lost too."""
    switch = datastore_mode.switch_on_refusal()
    if switch is not None:    # a switch-on runs or did not finish: the mode refusal's answer, not the outage's
        told = datastore_mode.refusal_fields(switch)
        return _err(503, told["code"], told["message"], reason=told["reason"], mode=told["mode"], action=told["action"])
    fields = datastore_mode.db_unavailable_fields()
    if _rights_refused(exc):    # the web unit's approval page tells the rights apart by it
        from ..enterprise.store.errors import RIGHTS_REASON
        fields = {**fields, "reason": RIGHTS_REASON}
    return _err(503, "ent_db_unavailable", _db_unavailable_message(exc), code="ent_db_unavailable", **fields)


def _db_busy_response(reason: str) -> JSONResponse:
    """503 `ent_db_unavailable` for a database that answers but could not do this request now: try again shortly."""
    from ..station.page import catalogue_text

    resp = _err(503, "ent_db_unavailable", catalogue_text("ent_db_busy", "Enterprise database is busy. Try again."),
                code="ent_db_unavailable", reason=reason)
    resp.headers["Retry-After"] = "2"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _admins_local_only_message() -> str:
    from ..station.page import catalogue_text

    return catalogue_text(
        "ent_auth_admins_local_only_denied",
        "Administrator accounts must sign in with a local account.",
    )


_LEGACY_MFA_CODES = {
    "invalid_credentials": "invalid_mfa_code",
    "invalid_pending_ref": "invalid_mfa_token",
    "too_many_attempts": "invalid_mfa_token",
}


def _store_error_response(e: Exception) -> JSONResponse | None:
    """Translate PostgreSQL store and helper refusal exceptions (never 401 on DB outage)."""
    try:
        from ..enterprise.store.errors import (PermissionDenied, RoleCheckError, SchemaIncompatibleError, StoreBusy,
                                               StoreUnavailable, TransactionConflict, busy_reason)
    except ImportError:
        StoreUnavailable = SchemaIncompatibleError = RoleCheckError = PermissionDenied = ()  # type: ignore[assignment]
        StoreBusy = TransactionConflict = ()  # type: ignore[assignment]
        busy_reason = lambda _exc: None  # noqa: E731 - no Enterprise store, nothing is busy
    try:
        from ..enterprise.auth.helper_client import HelperRefused
    except ImportError:
        HelperRefused = ()  # type: ignore[assignment]
    # before StoreUnavailable, its base; moved_store.Unreachable keeps a busy pool's reason, not its class
    if StoreBusy and (isinstance(e, StoreBusy) or isinstance(e, StoreUnavailable) and e.reason == "pool_exhausted"):
        return _db_busy_response(e.reason)
    if TransactionConflict and isinstance(e, TransactionConflict):
        return _db_busy_response("conflict")
    if (StoreUnavailable and isinstance(e, StoreUnavailable)) or (RoleCheckError and isinstance(e, RoleCheckError)):
        resp = _db_unavailable_response(e)
        resp.headers["Retry-After"] = "30"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    if SchemaIncompatibleError and isinstance(e, SchemaIncompatibleError):
        return _err(
            503,
            "schema_incompatible",
            str(e) or "Enterprise database schema is incompatible",
            code="schema_incompatible",
        )
    if PermissionDenied and isinstance(e, PermissionDenied):
        if _rights_refused(e):    # the Hub's role lacks a right: signing in again would not help
            return _db_unavailable_response(e)
        return JSONResponse(
            {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
            status_code=401,
        )
    if HelperRefused and isinstance(e, HelperRefused):
        if e.status == 503:
            code = e.code or "ent_db_unavailable"
            if code == "ent_db_unavailable":
                reason = busy_reason(e)
                return _db_busy_response(reason) if reason else _db_unavailable_response(e)
            return _err(503, code, e.error or "service unavailable", code=code)
        extra = dict(e.extra)
        code = e.code or ("rate_limited" if e.status == 429 else "forbidden")
        resp = _err(e.status, code, e.error or code, code=code, **extra)
        if e.status == 429 and extra.get("wait_s"):
            resp.headers["Retry-After"] = str(max(1, int(extra["wait_s"])))
        return resp
    return None


def _key_floor_refusal(principal, e: Exception) -> JSONResponse | None:
    """Return 403 step_up_unavailable when a service account key is short of an assurance floor."""
    if principal is None or getattr(principal, "type", None) not in ("service", "service_account"):
        return None
    try:
        from ..enterprise.store.errors import PermissionDenied
    except ImportError:
        return None
    if not isinstance(e, PermissionDenied):
        return None
    from .. import enterprise
    from ..enterprise.auth import policy_eval

    try:
        pol = enterprise.policy.load_policy()
    except Exception:  # noqa: BLE001
        return None
    if all(policy_eval.floor_ok(principal, f, pol) for f in ("manager", "auditor", "admin", "admin_function")):
        return None
    return _err(
        403,
        "step_up_unavailable",
        "this needs a stronger sign-in, which a service account cannot provide",
        code="step_up_unavailable",
    )


def _bridge_error(e: Exception) -> JSONResponse | None:
    """Slot mapping, loading and usage errors; None for anything else."""
    from ..plugins.print_management import control_gate

    if isinstance(e, control_gate.ControlBlocked):
        return _err(409, e.code, str(e))
    if isinstance(e, auto_slot.AutoError):
        return _err(e.status, e.code, e.message)
    if isinstance(e, usage.UsageError):
        return _err(e.status, e.code, str(e))
    if isinstance(e, mapping.AlreadyRunning):
        return _err(409, "already_running", e.message)
    if isinstance(e, mapping.CertChanged):
        return _err(409, "cert_changed", CERT_CHANGED)
    if isinstance(e, PrinterBusy):
        return _err(409, "printer_busy", f"the printer is busy ({e}); try again once it is idle")
    if isinstance(e, NoStatus):
        return _err(409, "printer_offline", str(e))
    if isinstance(e, PrinterOffline):
        return _err(409, "printer_offline", OFFLINE)
    if isinstance(e, loading.SlotInUse):
        return _err(409, "slot_in_use", str(e))
    if isinstance(e, loading.NoPreset):
        return _err(409, "no_preset", str(e))
    if isinstance(e, UnknownPrinter):
        return _err(404, "not_found", "no such printer")
    if isinstance(e, loading.NotFound):
        return _err(404, "not_found", str(e))
    if isinstance(e, family.ModuleOff):
        return _module_off(e.family)
    if isinstance(e, family.NotSupported):
        return _err(409, "not_supported", str(e) or "this printer does not support that")
    if isinstance(e, family.RecordedByMoonraker):
        return _err(409, "recorded_by_moonraker", family.recorded_by_moonraker_text(config.load()))
    return None


def _datastore_refusal_response(e: Exception) -> JSONResponse | None:
    """A database mode refusal (raised here, or the native inventory service's 503 that carries one): 503 with its
    reason and action, never 500 or 502. The detail goes to the log only."""
    refused = datastore_mode.refusal_from(e)
    if refused is None:
        return None
    from ..setup_page.refusal_log import log_datastore_refusal
    log_datastore_refusal("", refused)
    fields = datastore_mode.refusal_fields(refused)
    partial = getattr(e, "partial", None)       # an add that stopped part-way keeps the spools it already made
    extra = {"partial_spool_ids": list(partial.spool_ids)} if partial is not None else {}
    from ..datastore_status import stopped_action_id
    if stopped := stopped_action_id(fields["reason"]):      # a field of its own: the others stay as an older app reads them
        extra["stopped"] = stopped
    resp = _err(503, fields["code"], fields["message"], reason=fields["reason"], mode=fields["mode"],
                action=fields["action"], **extra)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def keyed_response(e: Exception) -> JSONResponse | None:
    """The refusal of a save that carries an id, with what its client may do now (`save_request.state_after`); None for an
    error that says nothing about the save."""
    from ..inventory import save_request
    state = save_request.state_after(e)
    if state is None:
        return None
    return save_request.with_fields(_to_response(e), save_state=state)


def maintenance_text(e: Exception) -> str | None:
    """The plain sentence when `e` (or what it was raised from) is the inventory service's maintenance refusal."""
    from ..inventory_client import MAINTENANCE_CODE, InventoryError
    for err in (e, e.__cause__):
        if isinstance(err, InventoryError) and err.status == 503 and err.body.get("code") == MAINTENANCE_CODE:
            from ..station.page import catalogue_text
            return catalogue_text("inventory_maintenance",
                                  "The inventory is being maintained. Try again in a minute.")
    return None


def _to_response(e: Exception) -> JSONResponse:
    from ..inventory.save_replay import SaveError
    refused = _datastore_refusal_response(e)
    if refused is not None:
        return refused
    mapped = _store_error_response(e)
    if mapped is not None:
        return mapped
    if isinstance(e, http_body.BodyTooLarge):
        return _err(413, "too_large", http_body.too_large_text())
    if isinstance(e, http_body.BadBody):
        return _err(400, "bad_request", str(e))
    if isinstance(e, HTTPException):
        return _http_error(e)
    if isinstance(e, demo.DemoError):
        return _err(409 if isinstance(e, (demo.NotInDemo, demo.DisabledInEnterprise)) else 400, e.code, e.message)
    if isinstance(e, ProfileError):
        if e.status >= 500:
            log.error("profiles error %s", e.code, exc_info=e)
        return _err(e.status, e.code, e.message, **e.extra)
    if isinstance(e, PhotoError):
        return _err(400, "bad_photo", str(e))
    if isinstance(e, CapReached):
        return _err(429, "daily_cap", str(e))
    if isinstance(e, RefundRefused):
        return _err(409, "refund_refused", str(e))
    if isinstance(e, ReadError):
        return _err(404 if e.code == "not_found" else 502, e.code, e.message, read_id=e.read_id)
    if isinstance(e, SaveError):
        from ..inventory import save_request
        status, fields = save_request.refusal(e)
        return JSONResponse(fields, status_code=status, headers={"Cache-Control": "no-store"})
    if isinstance(e, TagConflict):
        return _err(409, "tag_conflict", str(e), reason=e.reason, other_spool=e.other)
    if isinstance(e, NotCheckedOut):
        return _err(409, "not_checked_out", str(e))
    busy = maintenance_text(e)
    if busy is not None:
        extra = {"partial_spool_ids": e.partial.spool_ids} if isinstance(e, AddFailed) else {}
        return _err(503, "inventory_maintenance", busy, **extra)
    if isinstance(e, AddFailed):
        return _err(502, "spoolman_error", e.shown, partial_spool_ids=e.partial.spool_ids)
    if isinstance(e, SpoolmanError):
        if e.unsure:        # a write was sent and no result came back: it may be stored, never a plain failure
            from ..station.page import catalogue_text
            return _err(500, UNCONFIRMED_CODE, catalogue_text("ent_db_unconfirmed",    # literals: the catalogue rule reads them here
                        "The database did not confirm the change. It may have been stored: check before you try again."))
        if e.status is None:
            return _err(503, "spoolman_unreachable",
                        "The inventory does not answer; check the Hub's inventory service: sudo spoolwarden status")
        if e.status == 404:
            return _err(404, "not_found", _not_found_text(e))
        return _err(502, "spoolman_error", e.shown)
    bridge = _bridge_error(e)
    if bridge is not None:
        return bridge
    if isinstance(e, ValueError):
        field = getattr(e, "field", None)
        problems = getattr(e, "problems", None)
        return _err(
            400,
            "bad_request",
            str(e),
            **({"field": field} if isinstance(field, str) else {}),
            **({"problems": problems} if isinstance(problems, list) else {}),
        )
    log.error("internal error", exc_info=e)
    return _err(500, "internal", "internal error")


def _not_found_text(e: SpoolmanError) -> str:
    """The sentence of an inventory 404: the record it names when the inventory said which, never the raw transport
    line (method, path and body) the client builds from the refusal."""
    said = e.body.get("message") if isinstance(e.body, dict) else None
    named = _NOT_FOUND_RE.fullmatch(said.strip()) if isinstance(said, str) else None
    if named:
        return f"{named[1].capitalize()} {named[2]} is not in the inventory."
    if str(e).startswith("spoolman "):
        return "Not found in the inventory."
    return f"not found in the inventory: {e}"


def _module_off(module: str) -> JSONResponse:
    return _err(409, "module_off", f"the {module} module is turned off on this server", module=module)


def _gated(routes: list[Route], module: str, on: frozenset[str]) -> list[Route]:
    """Return ``routes`` when ``module`` is on; otherwise 409 ``module_off`` after auth."""
    if module in on:
        return routes

    @_authed
    async def off(request: Request):
        return _module_off(module)

    return [Route(r.path, off, methods=sorted(r.methods or ())) for r in routes]


def _emit_store_refusal(request: Request, e: Exception) -> None:
    """Emit an ``auth.denied`` audit event when PostgreSQL refuses a request (SQLSTATE 42501)."""
    try:
        from ..enterprise.store.errors import PermissionDenied
    except ImportError:
        return
    if not isinstance(e, PermissionDenied):
        return
    user = getattr(request.state, "user", None)
    device = getattr(request.state, "device", None)
    if isinstance(user, dict) and user.get("id"):
        if str(user.get("type") or "") in ("service", "service_account"):
            actor = {"type": "service", "id": str(user["id"]), "name": str(user.get("name") or "")}
        else:
            actor = {"type": "user", "id": str(user["id"]), "name": str(user.get("username") or "")}
    elif device:
        actor = {"type": "device", "id": str(device)}
    else:
        actor = dict(event_sink.HUB)
    _emit_auth_denied(request.scope["path"], request.method, "database", actor)


def _handle(fn):
    @datastore_mode.one_settings_reading
    @functools.wraps(fn)
    async def wrapper(request: Request):
        try:
            return await fn(request)
        except Exception as e:  # noqa: BLE001
            await run_in_threadpool(_emit_store_refusal, request, e)
            refused = await run_in_threadpool(_key_floor_refusal, getattr(request.state, "principal", None), e)
            return refused if refused is not None else _to_response(e)

    return wrapper


STATION_PREFIX = "/api/station/"
# the web unit's push subscriptions in ENTERPRISE_PG (api/routes_push.py); web-unit only, see WEB_ONLY_PATHS
PUSH_WEB_ROUTES = (
    ("POST", "/api/push/web/add"),
    ("POST", "/api/push/web/preferences"),
    ("POST", "/api/push/web/remove"),
    ("POST", "/api/push/web/subs"),
    ("POST", "/api/push/web/recipients"),
    ("POST", "/api/push/web/confirmed"),
    ("POST", "/api/push/web/digest"),
)
# the station's fingerprint and the tag pins for the web unit (api/routes_web_station.py); web-unit only
STATION_WEB_ROUTES = (
    ("POST", "/api/web/station/info"),
    ("POST", "/api/web/station/pin"),
    ("POST", "/api/web/station/pin_first"),
)
OAUTH_WEB_ROUTES = (("POST", "/api/oauth/web/state"), ("POST", "/api/oauth/web/change"))  # the web unit's connector sign-ins
WEB_ROUTES = (  # the kit routes the web unit's token may call
    ("POST", "/api/auth/approver"),
    ("GET", "/api/security"),
    ("GET", "/api/printers"),
    ("POST", "/api/printers"),
    ("POST", "/api/printers/scan"),
    ("POST", "/api/printers/test"),
    ("GET", "/api/printers/{id}"),
    ("PATCH", "/api/printers/{id}"),
    ("DELETE", "/api/printers/{id}"),
    ("GET", "/api/printers/{id}/usage"),
    ("GET", "/api/printers/{id}/map"),
    ("POST", "/api/printers/{id}/map"),
    ("POST", "/api/printers/{id}/report"),
    ("GET", "/api/printers/{id}/manual-map"),
    ("POST", "/api/printers/{id}/manual-map/start"),
    ("POST", "/api/printers/{id}/manual-map/confirm"),
    ("POST", "/api/printers/{id}/manual-map/skip"),
    ("POST", "/api/printers/{id}/manual-map/stop"),
    ("POST", "/api/printers/{id}/manual-map/offer"),
    ("POST", "/api/printers/{id}/command"),
    ("POST", "/api/printers/{id}/slots/auto/load"),
    ("POST", "/api/printers/{id}/auto/choose"),
    ("POST", "/api/printers/{id}/auto/cancel"),
    ("POST", "/api/printers/{id}/slots/{label}/load"),
    ("POST", "/api/printers/{id}/slots/{label}/unload"),
    ("POST", "/api/printers/{id}/slots/{label}/clear"),
    ("GET", "/api/printers/{id}/camera.mjpeg"),
    ("GET", "/api/printers/{id}/camera/{name:path}"),
    ("POST", "/api/usage/{entry_id}/undo"),
    ("POST", "/api/usage/{entry_id}/settle"),
    ("POST", "/api/intake/cap/take"),
    ("POST", "/api/intake/cap/refund"),
    ("GET", "/api/intake/orders"),
    ("GET", "/api/intake/share-corrections"),
    ("GET", "/api/library/local"),
    ("POST", "/api/library/local/form"),
    ("DELETE", "/api/library/local/{id}"),
    ("POST", "/api/profiles/web/line_add"),
    ("POST", "/api/profiles/web/line_new"),
    ("POST", "/api/profiles/web/generate"),
    ("POST", "/api/profiles/web/updates_accept"),
    ("POST", "/api/profiles/web/restore_deleted"),
    ("GET", "/api/events"),
    ("POST", "/api/events/web"),
    ("POST", "/api/events/{id}/undo"),
    ("GET", "/api/alerts"),
    ("POST", "/api/alerts/test"),
    ("GET", "/api/spools/low"),
    ("GET", "/api/storage-use"),
    ("GET", "/api/health"),
    ("GET", "/api/datastore-status"),
    ("GET", "/api/analytics"),
    ("GET", "/api/export/{set}.csv"),
    ("GET", "/api/hub"),
    ("GET", "/api/languages"),
    ("GET", "/api/strings/{name}"),
    ("GET", "/api/voice"),
    ("GET", "/api/spools/{id:int}/label.svg"),
    ("POST", "/api/spools/{id}/return"),
    ("GET", "/api/inventory/state"),
    ("GET", "/api/inventory/api-clients"),
    ("GET", "/api/inventory/report"),
    ("GET", "/api/inventory/fields/{entity}"),
    ("GET", "/api/inventory/currency"),
    ("PATCH", "/api/vendors/{id:int}"),
    *PUSH_WEB_ROUTES,
    *STATION_WEB_ROUTES,
    *OAUTH_WEB_ROUTES,
)
def _compile_route_index(routes) -> dict[str, tuple[re.Pattern[str], ...]]:
    by_method: dict[str, list[re.Pattern[str]]] = {}
    for method, route in routes:
        rx = re.compile(re.sub(r"\{\w+(?::int)?\}", "[^/]+", re.sub(r"\{\w+:path\}", ".+", route)))
        by_method.setdefault(method, []).append(rx)
    return {method: tuple(patterns) for method, patterns in by_method.items()}


_WEB_MATCH = _compile_route_index(WEB_ROUTES)
ENTERPRISE_WEB_ROUTES = (
    ("POST", "/api/intake/add"),
    ("POST", "/api/spools/{id:int}/link"),
)
_ENTERPRISE_WEB_MATCH = _compile_route_index(ENTERPRISE_WEB_ROUTES)
WEB_SAVE_ROUTES = (("POST", "/api/web/add"), ("POST", "/api/web/open"))  # the web unit's on a Hub without a sign-in (`_web_save_may`)
HOME_WEB_ROUTES = (("PATCH", "/api/voice"), ("POST", "/api/voice/test"), ("PATCH", "/api/alerts"))
_HOME_WEB_ROUTE_SET = frozenset(HOME_WEB_ROUTES)
WEB_ONLY_PREFIX = "/api/profiles/web/"
WEB_ONLY_PATHS = ("/api/events/web", "/api/auth/approver", *(path for _, path in WEB_SAVE_ROUTES),
                  *(path for _, path in PUSH_WEB_ROUTES), *(path for _, path in STATION_WEB_ROUTES),
                  *(path for _, path in OAUTH_WEB_ROUTES))  # kit routes callable only by the web unit
_WEB_ONLY_PATH_SET = frozenset(WEB_ONLY_PATHS)

VIEWER_ROUTES = (
    ("GET", "/api/info"),
    ("GET", "/api/ready"),
    ("GET", "/api/hub"),
    ("GET", "/api/voice"),
    ("GET", "/api/events"),
    ("GET", "/api/alerts"),
    ("GET", "/api/printers"),
    ("GET", "/api/printers/{id}"),
    ("GET", "/api/printers/{id}/usage"),
    ("GET", "/api/printers/{id}/camera.mjpeg"),
    ("GET", "/api/printers/{id}/camera/{name:path}"),
    ("GET", "/api/spools"),
    ("GET", "/api/spools/{id}"),
    ("GET", "/api/spools/low"),
    ("GET", "/api/storage"),
    ("GET", "/api/storage-use"),
    ("GET", "/api/health"),
    ("GET", "/api/datastore-status"),
    ("GET", "/api/analytics"),
)


def _compile_route_patterns(routes):
    return _compile_route_index(routes)


_VIEWER_MATCH = _compile_route_index(VIEWER_ROUTES)
HA_CONTROL_ROUTES = frozenset(VIEWER_ROUTES) | {
    ("POST", "/api/printers/{id}/command"),
    ("POST", "/api/printers/{id}/slots/{label}/load"),
    ("POST", "/api/printers/{id}/slots/auto/load"),
    ("POST", "/api/printers/{id}/slots/{label}/unload"),
    ("POST", "/api/printers/{id}/slots/{label}/clear"),
}
_HA_CONTROL_MATCH = _compile_route_index(HA_CONTROL_ROUTES)


def _current_checks() -> list[dict]:
    """Return redacted health status rows for ``GET /api/health``."""
    from .. import moved_store, redact, status

    try:
        with config.asked_once():
            with moved_store.shared():    # the settings and the printer registry
                cfg = config.load()
                known = redact.known_values(cfg)
            with status.kept_unit_answers():
                rows = status.collect(cfg)
        return [
            {"key": r.key, "group": r.group, "text": redact.text(r.text, known), "state": "ok" if r.state == status.OK else "look"}
            for r in rows
            if r.key and r.state in (status.OK, status.FAIL)
        ]
    except Exception:  # noqa: BLE001
        log.exception("health: the current checks cannot be read")
        # one row to look at, not an empty list: no rows would read as "nothing to look at"
        return [{"key": "hub.checks", "group": "Hub", "state": "look",
                 "text": "The Hub's current checks could not be read; its log says why"}]


def _device_name(device: str | None) -> str:
    if not device:
        return ""
    try:
        return next((d.get("name") or device for d in pairing.devices() if d.get("id") == device), device)
    except Exception as exc:  # noqa: BLE001
        if datastore_mode.refusal_from(exc) is not None:
            raise
        return device


_ORIG_DEVICE_NAME = _device_name


def _is_cli_device(device: str) -> bool:
    """Whether `device` is the Hub's own command-line pairing (the only caller that may hand over command-line events)."""
    try:
        return any(d["id"] == device and d["name"] == CLI_DEVICE for d in pairing.devices())
    except Exception as exc:  # noqa: BLE001
        if datastore_mode.refusal_from(exc) is not None:
            raise
        return False


def _is_intake_device(device: str) -> bool:
    try:
        return any(d["id"] == device and d["name"] == INTAKE_DEVICE for d in pairing.devices())
    except Exception as exc:  # noqa: BLE001
        if datastore_mode.refusal_from(exc) is not None:
            raise
        return False


def _actor_name(actor: dict, device: str) -> str:
    if _device_name is not _ORIG_DEVICE_NAME:
        dev_name_fn = _device_name
    else:
        pkg = sys.modules.get(__package__)
        pkg_fn = getattr(pkg, "_device_name", _ORIG_DEVICE_NAME) if pkg is not None else _ORIG_DEVICE_NAME
        dev_name_fn = pkg_fn if pkg_fn is not _ORIG_DEVICE_NAME else _device_name
    name = dev_name_fn(device)
    if name == CLI_DEVICE and not _enterprise_on():
        actor.pop("id", None)
        actor["type"] = "cli"
        return ""
    return name


def _auth_on() -> bool:
    """Whether a sign-in or authorization gate applies Enterprise rules, read per request: the database mode decides
    in ENTERPRISE_PG, MIGRATING and RECOVERY_REQUIRED and in LEGACY_SPLIT with the settings lost, the module flag
    otherwise (see enterprise.auth_enabled)."""
    from .. import enterprise
    return enterprise.auth_enabled()


def _enterprise_on() -> bool:
    try:
        return datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(config.load_bootstrap())
    except Exception:  # noqa: BLE001
        return True


def _web_may(method: str, path: str) -> bool:
    return any(rx.fullmatch(path) for rx in _WEB_MATCH.get(method, ()))


def _enterprise_web_may(method: str, path: str) -> bool:
    patterns = _ENTERPRISE_WEB_MATCH.get(method)
    return bool(patterns and any(rx.fullmatch(path) for rx in patterns) and _auth_on())


def _home_web_may(method: str, path: str) -> bool:
    return (method, path) in _HOME_WEB_ROUTE_SET


FORWARD_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")  # a program that passes a request on adds one of these


def _web_save_may(request: Request, device: str) -> bool:
    """The separate web page service, asking from this computer with its own pairing, may have the Hub add and open spools
    while that service is switched on and the Hub has no sign-in. With a sign-in the person's right decides, and that
    service then writes as it always did. In ENTERPRISE_PG it may also have the Hub add, where only the Hub writes the
    records of saves. It asks directly, so a request that was passed on is not its own."""
    if (request.method, request.scope["path"]) not in WEB_SAVE_ROUTES:
        return False
    mode = datastore_mode.read_mode().mode
    here = ((mode == datastore_mode.HOME and not _auth_on())
            or (mode == datastore_mode.ENTERPRISE_PG and request.scope["path"] == "/api/web/add"))
    return (here and _own_address(request) is not None
            and not any(name in request.headers for name in FORWARD_HEADERS)
            and not request.headers.get(READER_HEADER) and _device_kind(device, "web") == "web"
            and "web" in modules.enabled(config.load_bootstrap()))


def _viewer_may(method: str, path: str) -> bool:
    return any(rx.fullmatch(path) for rx in _VIEWER_MATCH.get(method, ()))


def _ha_control_may(method: str, path: str) -> bool:
    return any(rx.fullmatch(path) for rx in _HA_CONTROL_MATCH.get(method, ()))


_PRINTER_WRITE = re.compile(r"/api/printers(?:/[^/]+)?")
_PRINTER_POST_PATHS = frozenset({"/api/printers", "/api/printers/test", "/api/printers/scan"})  # printer changes by POST
_PRINTER_WRITE_METHODS = frozenset({"PATCH", "DELETE"})
PUBLIC_PRINTER_CHANGES_OFF = (
    'Printer changes from the public address are off. Turn on "Allow changes from '
    'the public address" on the setup page (Settings, Security), or use the page on the home network.'
)


def _printer_write(method: str, path: str) -> bool:
    return (
        (method == "POST" and path in _PRINTER_POST_PATHS)
        or (method in _PRINTER_WRITE_METHODS and path != "/api/printers" and bool(_PRINTER_WRITE.fullmatch(path)))
    )


def _web_printer_changes_ok(device: str) -> bool:
    if (config.load().get("web") or {}).get("printer_changes") is True:
        return True
    return any(d["id"] == device and d["name"] == INTAKE_DEVICE for d in pairing.devices())


def _home_changes_ok(device: str) -> bool:
    """The alert and voice writes: the Hub's own page at home always, the web unit while both public flags are on."""
    return _is_intake_device(device) or security_limits.public_state(config.load()) == "on"


def _enterprise_info(cfg: dict, on: frozenset[str], client=None) -> dict:
    """Enterprise auth capabilities for ``GET /api/info``. `on` is the startup set; the database mode can force
    sign-in per request."""
    from .. import enterprise as _ent
    if not _ent.auth_enabled(on="enterprise" in on):
        return {"enabled": False, "login_required": False, "methods": []}
    from ..enterprise import policy as ent_policy
    from ..enterprise import store as ent_store
    from ..enterprise.auth import registry
    from ..enterprise.auth.types import ClientContext
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable

    if client is None:
        client = ClientContext(kind="client", surface="api", client_type="api", client_ip="")
    try:
        pub = ent_store.get("service").read.public_policy()
        toggles = set(pub.toggles_on)
        admins_local_only = bool(pub.admins_local_only)
        registry.ensure_builtins_loaded()
        first = registry.first_factors(ent_policy.load_policy(), client)
    except StoreUnavailable:
        if break_glass.is_active():
            return {"enabled": True, "login_required": False, "admins_local_only": False, "methods": []}
        raise
    overlay = break_glass.overlay_toggles({k: True for k in toggles})
    toggles = {k for k, v in overlay.items() if v}
    methods: list[str] = []
    for prov in first:
        name = registry.sign_in_method(prov)
        if name not in methods:
            methods.append(name)
    return {
        "enabled": True,
        "login_required": "multiuser_login" in toggles,
        "admins_local_only": admins_local_only,
        "methods": methods,
    }


def _principal_from_session(sess: dict, perms: dict[str, int]):
    from ..enterprise.auth.types import Assurance, Principal

    raw_at = sess.get("auth_time")
    if isinstance(raw_at, datetime):
        auth_dt = raw_at if raw_at.tzinfo is not None else raw_at.replace(tzinfo=timezone.utc)
    else:
        auth_dt = datetime.fromtimestamp(float(raw_at or time.time()), tz=timezone.utc)
    raw_aal = int(sess.get("aal") or 1)
    aal = 3 if raw_aal >= 3 else (2 if raw_aal == 2 else 1)
    return Principal(
        type="user",
        id=str(sess["user_id"]),
        username=str(sess["username"]),
        role_id=str(sess["role"]),
        admin_class=bool(sess.get("role_admin_class")),
        assurance=Assurance(
            amr=tuple(sess.get("amr") or ()),
            aal=aal,
            phishing_resistant=bool(sess.get("phishing_resistant")),
            auth_time=auth_dt,
        ),
        session_id=str(sess["id"]),
        source=str(sess.get("source") or "local"),
        auth_method=str(sess.get("auth_method") or "local"),
        restrictions=tuple(sess.get("restrictions") or ()),
        sealed=bool(sess.get("sealed")),
        permissions=dict(perms),
    )


def _verify_enterprise_token(token: str, *, touch: bool = True) -> tuple[dict | None, object | None, str | None]:
    """Verify an Enterprise user Bearer token."""
    if not _auth_on():
        return None, None, None
    from .. import enterprise

    sess = enterprise.sessions.validate_session(token) if touch else enterprise.sessions.validate_session(token, touch=False)
    if sess is None:
        return None, None, "session_expired" if token.startswith(("fks_", "fk_")) else "unauthorized"
    datastore_mode.refuse_damaged_modules()
    role_id = str(sess.get("role") or "")
    perms = enterprise.rbac.effective_permissions(role_id)
    principal = _principal_from_session(sess, perms)
    restrictions = list(principal.restrictions)
    return (
        {
            "id": principal.id,
            "username": principal.username,
            "source": principal.source,
            "role": role_id,
            "role_admin_class": principal.admin_class,
            "permissions": [k for k, lvl in perms.items() if lvl > 0],
            "session_id": principal.session_id,
            "auth_method": principal.auth_method,
            "amr": list(principal.assurance.amr),
            "aal": principal.assurance.aal,
            "phishing_resistant": principal.assurance.phishing_resistant,
            "restrictions": restrictions,
            "sealed": principal.sealed,
            "must_change_password": ("change_password" in restrictions) or bool(sess.get("must_change_password")),
            "mfa_enroll_required": ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required")),
            "mfa_enrolled": bool(sess.get("mfa_enrolled")),
            "mfa_satisfied": bool(sess.get("mfa_satisfied")),
        },
        principal,
        None,
    )


def _check_service_account_token(token: str, client_ip: str) -> tuple[dict | None, object | None, str | None]:
    """`_verify_service_account_token` plus, on a refusal, an internal reason code for the log and the audit event
    (never for the caller, RTA-X0176 decision 3A): `enterprise_off`, `verifier_unavailable`, `rejected_no_address`
    (the store refused it and the Hub could not read the caller's address, so no address list could match), or
    `rejected` (the store's one check refused it: unknown, inactive or revoked, expired, disabled, owner gone or role
    too wide, or an address outside the account's list are not told apart there)."""
    if not _auth_on():
        return None, None, "enterprise_off"
    from .. import enterprise
    from ..enterprise.auth.types import Principal, inet_or_none

    sa_mod = getattr(enterprise, "service_accounts", None)
    if sa_mod is None:
        try:
            from ..enterprise import service_accounts as sa_mod
        except ImportError:
            return None, None, "verifier_unavailable"
    caller_ip = inet_or_none(client_ip)
    sa = sa_mod.verify_token(token, client_ip=caller_ip or "")
    if sa is None:
        return None, None, "rejected" if caller_ip else "rejected_no_address"
    datastore_mode.refuse_damaged_modules()
    role_id = str(sa.get("role") or "")
    perms = enterprise.rbac.effective_permissions(role_id) if role_id else {}
    principal = Principal.from_service_account(str(sa["id"]), role_id, perms)
    return sa, principal, None


def _verify_service_account_token(token: str, client_ip: str) -> tuple[dict | None, object | None]:
    """Verify an Enterprise ``fka_`` service account Bearer token and resolve a Principal."""
    sa, principal, _reason = _check_service_account_token(token, client_ip)
    return sa, principal


REFUSAL_EVENT_GAP = 300.0   # s: at most one refused-`fka_` audit event per caller address and reason (sign-in IP window)
REFUSAL_EVENT_KEYS = 128    # address-and-reason pairs remembered for that gap; while all are live, new ones write nothing
_refusal_seen: OrderedDict = OrderedDict()  # (address, reason) -> [time of its last event, refusals held back since]
_refusal_held = [0]         # refusals held back while the table was full, or of entries forgotten with a count
_refusal_lock = threading.Lock()  # guards _refusal_seen and _refusal_held


def _refusal_due(ip: str, reason: str) -> int | None:
    """None when this refusal's audit event and log line are held back (counted for a later one), else how many were
    held back to report with it: this pair's own since its last event, plus those held back while the table was full.
    Unauthenticated input: one event per address and reason per REFUSAL_EVENT_GAP, in a table of at most
    REFUSAL_EVENT_KEYS pairs, so a flood of refused tokens cannot grow the audit store (RTA-X0176)."""
    now = time.monotonic()
    key = (ip, reason)
    with _refusal_lock:
        entry = _refusal_seen.get(key)
        if entry is not None and now - entry[0] < REFUSAL_EVENT_GAP:
            entry[1] += 1
            return None
        if entry is None:
            while len(_refusal_seen) >= REFUSAL_EVENT_KEYS:     # full: forget expired pairs, oldest event first
                at, held = next(iter(_refusal_seen.values()))
                if now - at < REFUSAL_EVENT_GAP:
                    _refusal_held[0] += 1                       # every pair is live: no event for a new one
                    return None
                _refusal_seen.popitem(last=False)
                _refusal_held[0] += held
        own = entry[1] if entry is not None else 0
        _refusal_seen[key] = [now, 0]
        _refusal_seen.move_to_end(key)
        held, _refusal_held[0] = own + _refusal_held[0], 0
        return held


def _peer_ip(client_ip: str) -> str:
    """`client_ip` as a canonical address, or "" when it is none (one throttle entry for every unreadable caller)."""
    try:
        return str(ipaddress.ip_address(str(client_ip or "").split("%", 1)[0]))
    except ValueError:
        return ""


def _emit_service_account_refused(client_ip: str, reason: str, held: int = 0) -> None:
    """The audit event of a refused `fka_` token: its internal reason code and how many refusals were held back
    before it (`suppressed`), never the token (RTA-X0176)."""
    data = {"username": "", "method": "service_account", "ip": client_ip, "reason": reason}
    if held:
        data["suppressed"] = held
    try:
        event_sink.emit("auth.login_failed", {"type": "hub", "id": "service_account"}, data)
    except Exception:  # noqa: BLE001 - the refusal stands without its event
        pass


_LEGACY_KINDS = frozenset({"legacy", "ha"})


def _device_kind(device: str | None, scope: str | None) -> str:
    if scope == "station":
        return "station"
    if scope in (pairing.VIEWER_ROLE, pairing.HA_CONTROL_ROLE):
        return "ha"
    name = pairing.device_name(device) if device else None
    if scope == "web":
        return "intake" if name == INTAKE_DEVICE else "web"
    if name == CLI_DEVICE:
        return "cli"
    if name == INTAKE_DEVICE:
        return "intake"
    return "legacy"


def _legacy_device_tokens_disabled(device: str | None = None, scope: str | None = None, request_state=None) -> bool:
    if not _auth_on():
        return False
    from .. import enterprise
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable

    try:
        pol = enterprise.policy.load_policy()
    except StoreUnavailable:
        if break_glass.is_active():
            return False
        raise
    if request_state is not None:
        request_state.device_policy = pol    # for this request's address list check
    toggles = pol.get("toggles") or {}
    if not (bool(toggles.get("multiuser_login")) and not bool(toggles.get("allow_legacy_device_tokens"))):
        return False
    return _device_kind(device, scope) in _LEGACY_KINDS


READER_HEADER = "x-spoolwarden-reader"


def _device_caller(device: str, scope: str | None, reader: str = "") -> tuple[dict | None, object | None]:
    if not _auth_on():
        return None, None
    from .. import enterprise
    from ..enterprise import store as ent_store
    from ..enterprise.auth.types import Principal
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable

    kind = "reader" if reader and scope == "web" else _device_kind(device, scope)
    device_key = f"{kind}_role"
    try:
        with ent_store.get("service").read.device(device_key) as (_tx, resolved_role):
            role_id = str(resolved_role or "")
    except StoreUnavailable:
        if break_glass.is_active():
            return None, None
        raise
    perms = enterprise.rbac.effective_permissions(role_id) if role_id else {}
    principal = Principal.from_device(device_key, role_id, perms)
    return {"type": "device", "id": device, "kind": kind, "role": role_id}, principal


def _emit_auth_denied(path: str, method: str, required: str, actor: dict) -> None:
    try:
        get_providers().audit_sink.emit(
            "auth.denied",
            str(actor.get("id") or actor.get("type") or ""),
            {"method": method, "path": path, "required": required},
        )
    except Exception:
        pass
    try:
        event_sink.emit(
            "auth.denied",
            {"type": "hub", "id": path},
            {"method": method, "path": path, "required": required},
            actor=actor,
        )
    except Exception:
        pass


WEB_UNIT_HOP = "x-spoolwarden-web-unit"
APPROVAL_CLIENT = "mcp-approval"
# the routes where the web unit may vouch for the browser's address
_WEB_UNIT_HOP_PATHS = frozenset({"/api/auth/login", "/api/auth/mfa/verify", "/api/auth/me", "/api/auth/logout",
                                 "/api/web/add", "/api/voice", "/api/voice/test"})


def _own_address(request: Request):
    """The caller's address when the request comes from this computer, else None."""
    from ..setup_page import SetupPage

    try:
        peer = ipaddress.ip_address(SetupPage._ip(request))
    except ValueError:
        return None
    peer = getattr(peer, "ipv4_mapped", None) or peer
    return peer if peer.is_loopback else None


def _web_unit_hop_address(request: Request, *, client_type: str = "") -> str | None:
    tok = request.headers.get(WEB_UNIT_HOP, "").strip()
    if not tok:
        return None
    path = request.url.path
    if path not in _WEB_UNIT_HOP_PATHS:
        return None
    if path == "/api/auth/login" and client_type != APPROVAL_CLIENT:
        return None
    if _own_address(request) is None:
        return None
    got = pairing.authorize(tok)
    if got is None or got[1] != "web" or _device_kind(got[0], got[1]) != "web":
        return None
    return _client_address(request, peer_trusted=True)


def _web_unit_add_for_person(request: Request) -> bool:
    """A signed-in person's Add that the separate web page service passes on in ENTERPRISE_PG, vouched for by its own
    token: the one web-unit route a user's session reaches."""
    return (request.scope["path"] == "/api/web/add" and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG
            and _web_unit_hop_address(request) is not None)


def _need_settings() -> None:
    """Refuse a device API gate while the Hub settings are damaged: with the outage when the database policy cannot be
    read either, else 503 `recovery_required`."""
    from ..setup_page.auth_gate import _is_store_unavailable
    from ..setup_page.proxy import policy_read_state, sign_in_gate

    if not datastore_mode.enterprise_auth_forced():
        return
    damaged = sign_in_gate()[1]
    if damaged is None:
        return
    problem, _glass = policy_read_state()
    raise problem if problem is not None and _is_store_unavailable(problem) else damaged


def _client_address(request: Request, **kw) -> str:
    """The caller's address for a device API gate (SetupPage._effective_client_ip), refused while the settings are damaged."""
    from ..setup_page import SetupPage

    ip = SetupPage._effective_client_ip(request, **kw)
    _need_settings()
    return ip


def _admin_allowlist_denied_global(request: Request) -> JSONResponse | None:
    if not _auth_on():
        return None
    from .. import enterprise
    from ..setup_page import SetupPage

    pol = getattr(request.state, "device_policy", None) or enterprise.policy.load_policy()
    allowlist = (pol.get("network") or {}).get("admin_allowlist") or []
    if not allowlist:
        return None
    hop = _web_unit_hop_address(request)
    if hop is not None:
        try:
            addr = ipaddress.ip_address(hop)
            allowed = any(addr in ipaddress.ip_network(str(c).strip(), strict=False) for c in allowlist)
        except ValueError:
            allowed = False
        if not allowed:
            return _err(403, "admin_ip_denied", "admin IP not allowed")
        return None
    _need_settings()
    if not SetupPage._admin_ip_allowed(request, allowlist):
        return _err(403, "admin_ip_denied", "admin IP not allowed")
    return None


def _unsigned_address_denied(request: Request) -> JSONResponse | None:
    """The admin address list for an older unscoped pairing while sign-in for several users is off: it can then change
    what an administrator changes. This computer stays open."""
    from .. import enterprise
    from ..setup_page import SetupPage

    pol = getattr(request.state, "device_policy", None) or enterprise.policy.load_policy()
    toggles = pol.get("toggles") or {}
    if toggles.get("multiuser_login") or SetupPage._client_key(request) == "loopback":
        return None
    return _admin_allowlist_denied_global(request)


async def _in_account_gate(login_gate, place, fn):
    if not place.name or place.refuse:
        return await run_in_threadpool(fn)
    async with login_gate.account_gate(place.name, place.network, lane=place.lane):
        if place.lane != "proven":
            await login_gate.slow_down(place.name, place.slow_down_s)
        return await run_in_threadpool(fn)


def _gate_full(resp: JSONResponse) -> JSONResponse:
    from ..enterprise import users as ent_users

    resp.headers["Retry-After"] = str(max(1, int(math.ceil(ent_users.ADMIN_TARPIT_CAP_S))))
    return resp


def _step_up_denied(principal, method: str, path: str) -> dict | None:
    if path.startswith("/api/auth/") or principal is None or getattr(principal, "type", None) not in (
        "user",
        "service",
        "service_account",
    ):
        return None
    from .. import enterprise
    from ..enterprise.auth import signin

    req = enterprise.rbac.route_permission(method, path)
    if req is None:
        return None
    fn_key, need_level = req
    pol = enterprise.policy.load_policy()
    return signin.step_up_requirement(fn_key, need_level, principal, pol)


_AUDIT_EVENT_PREFIXES = event_kinds.SECURITY_MATCH


def _can_read_audit(request: Request) -> bool:
    return audit_read.may_read(getattr(request.state, "user", None))


def _feed_caller(request: Request) -> "audit_read.Caller | None":
    tok = getattr(request.state, "token", None)
    if isinstance(tok, str) and tok and getattr(request.state, "user", None) is not None:
        if tok.startswith("fka_"):
            from ..enterprise import service_accounts

            ip = service_accounts._normalize_client_ip(_client_address(request))
            return audit_read.caller("service_account", tok, ip)
        return audit_read.caller("user", tok)
    rc = getattr(request.state, "rbac_caller", None)
    if isinstance(rc, dict) and rc.get("type") == "device" and rc.get("kind"):
        return audit_read.caller("device", f"{rc['kind']}_role")
    return None


def _rbac_denied(user: dict, method: str, path: str) -> str | None:
    if path.startswith("/api/auth/"):
        return None
    from .. import enterprise

    if user.get("type") == "device":
        toggles = enterprise.policy.get_toggles()
        if not (toggles.get("multiuser_login") or toggles.get("rbac")):
            return None
    req = enterprise.rbac.route_permission(method, path)
    if req is None:
        return "unmapped"
    fn_key, need_level = req
    if (user.get("type") == "device" and user.get("role") in ("device-web", "device-intake")
            and (method, path) == ("GET", "/api/security")):
        return None     # the web unit's read-only view; the web app asks the signed-in user for system.settings itself
    if user.get("type") == "device" and user.get("kind") == "cli" and path == "/api/import/spools":
        # `import spools` hands its file to the Hub. It adds spools and nothing else, which the command line may do
        fn_key = "spools.inventory"
    if enterprise.rbac.allows(user.get("role", ""), fn_key, need_level):
        return None
    return fn_key


def _security_alerts_denied(request: Request, body) -> JSONResponse | None:
    from .. import alerts_api

    caller = getattr(request.state, "rbac_caller", None)
    if caller is None or not _auth_on():
        return None
    try:
        keys = alerts_api.security_changes(body)
    except alerts_api.AlertsRefused:
        return None
    if not keys:
        return None
    from .. import enterprise

    if caller.get("type") == "device":
        toggles = enterprise.policy.get_toggles()
        if not (toggles.get("multiuser_login") or toggles.get("rbac")):
            return None
    if enterprise.rbac.allows(caller.get("role", ""), "system.settings", enterprise.rbac.RW):
        return None
    _emit_auth_denied(
        request.scope["path"],
        request.method,
        "system.settings",
        {"type": caller.get("type") or "user", "id": caller.get("id") or ""},
    )
    return _err(
        403,
        "forbidden",
        f"permission denied: system.settings required to switch the security alerts ({', '.join(keys)})",
    )


_PC_SYNC_PATHS = frozenset({
    "/api/sync/state", "/api/sync/live", "/api/sync/system", "/api/sync/rebuild",
    "/api/sync/build", "/api/sync/installed", "/api/sync/heartbeat",
})  # Exact endpoints which accept a scoped PC proof.
_PC_SYNC_HEADER = "x-spoolwarden-pc"  # Paired PC bearer token accompanying an Enterprise user token.
_PC_REPAIR = "pc_repair_required"  # A request without a provable, still-paired PC identity.
_PC_LOGIN = "pc_login_required"  # A proved PC still needs a separately authorized user.


def _pc_multiuser() -> bool:
    if not _auth_on():
        return False
    from .. import enterprise
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable

    try:
        return bool(enterprise.policy.get_toggles().get("multiuser_login"))
    except StoreUnavailable:
        if break_glass.is_active():
            return False
        raise


def _pc_pairing_probe(request: Request) -> bool:
    return (request.method in ("GET", "HEAD") and request.scope["path"] == "/api/sync/state"
            and request.query_params.multi_items() == [("pairing", "1")])


# the 401 message on a PC Sync route asked without a token (RTA-X0215)
_PC_UNPAIRED = ("pair this PC with the Hub first (no token was sent): get a PC pairing link on the Hub "
                "(sudo spoolwarden pair --slicer-sync) and run spoolwarden-sync pair")


def _pc_repair():
    return _err(401, _PC_REPAIR, "The Hub cannot verify this PC. Get a new PC pairing link on the Hub and run spoolwarden-sync pair.")


def _pc_login():
    return _err(401, _PC_LOGIN, "This Hub requires a separate user sign-in. Run spoolwarden-sync login.")


def _pc_proof_device(token: str) -> tuple[str, str | None] | None:
    from ..profiles import builds

    got = pairing.authorize(token)
    if got is not None and (got[1] == pairing.PC_SYNC_SCOPE or (got[1] is None and got[0] == builds.owner())):
        return got
    return None


async def _pc_device_denied(device: tuple[str, str | None]) -> JSONResponse | None:
    if isinstance(get_providers().authorization, DefaultAuthorizationProvider):
        return None
    device_id, scope = device
    profile, _principal = await run_in_threadpool(_device_caller, device_id, scope)
    caller = {**(profile or {"type": "device", "id": device_id}), "scope": scope, "paired": True}
    return await _check_custom_authz(caller, denied_status=403)


async def _pc_user_device(request: Request, session_id: str) -> tuple[str | None, JSONResponse | None]:
    proofs = request.headers.getlist(_PC_SYNC_HEADER)
    if proofs:
        if len(proofs) != 1 or not proofs[0].strip() or len(proofs[0]) > 128:
            return None, _pc_repair()
        device = await run_in_threadpool(_pc_proof_device, proofs[0].strip())
    else:
        from ..profiles import builds

        legacy_owner = await run_in_threadpool(builds.owner)
        device = await run_in_threadpool(pairing.pc_sync_binding, session_id, legacy_owner)

    if device is None:
        return None, _pc_repair()
    denied = await _pc_device_denied(device)
    if denied is not None:
        return None, denied
    if proofs and session_id:
        await run_in_threadpool(pairing.remember_pc_sync_binding, session_id, device[0])
    return device[0], None


async def _check_device_scope(request: Request, device: str, scope: str, path: str) -> JSONResponse | None:
    home_ok = False
    if scope == "web" and _home_web_may(request.method, path):
        from ..enterprise.store.errors import StoreUnavailable
        try:    # the setting is in the database in ENTERPRISE_PG
            home_ok = await run_in_threadpool(_home_changes_ok, device)
        except StoreUnavailable as exc:
            return _store_error_response(exc)
    if scope == pairing.PC_SYNC_SCOPE and path not in _PC_SYNC_PATHS:
        return _err(403, "forbidden", "the PC pairing token is for the sync routes only")
    if await run_in_threadpool(_legacy_device_tokens_disabled, device, scope, request.state):
        return _err(403, "legacy_tokens_disabled", "Enterprise multi-user mode requires user authentication")
    if scope == "station" and not path.startswith(STATION_PREFIX):
        return _err(403, "forbidden", "the intake station's token is for the station's routes only")
    if (
        scope == "web"
        and not _web_may(request.method, path)
        and not home_ok
        and not await run_in_threadpool(_enterprise_web_may, request.method, path)
        and not await run_in_threadpool(_web_save_may, request, device)
    ):
        return _err(403, "forbidden", "the web unit's token is for the web unit's routes only")
    if scope == pairing.VIEWER_ROLE and not _viewer_may(request.method, path):
        return _err(403, "forbidden", "a viewer token may only read Hub status, printers, spools and health")
    if scope == pairing.HA_CONTROL_ROLE and not _ha_control_may(request.method, path):
        return _err(403, "forbidden", "a Home Assistant control token may only read status and control printers")
    if scope == "web" and _printer_write(request.method, path):
        from ..enterprise.store.errors import StoreUnavailable
        try:    # the setting is in the database in ENTERPRISE_PG (moved_store.Unreachable is a StoreUnavailable)
            allowed = await run_in_threadpool(_web_printer_changes_ok, device)
        except StoreUnavailable as exc:
            return _store_error_response(exc)
        if not allowed:
            return _err(403, "public_printer_changes_off", PUBLIC_PRINTER_CHANGES_OFF)
    if scope != "web" and (path.startswith(WEB_ONLY_PREFIX) or path in _WEB_ONLY_PATH_SET):
        return _err(403, "forbidden", "this route is for the web unit only")
    return None


async def _check_custom_authz(caller: dict | None, *, denied_status: int | None = None):
    providers = get_providers()
    if isinstance(providers.authorization, DefaultAuthorizationProvider):
        return None
    ok, reason = await run_in_threadpool(
        providers.authorization.check_api_access, caller, {"auth_policy": "paired"}
    )
    if not ok:
        status = denied_status if denied_status is not None else (403 if caller else 401)
        return _err(status, reason, reason)
    return None


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


_web_right_warned: list[float | None] = [None]  # when the Hub last warned that the web unit's role lacks a right


def _web_right_cure(right: str) -> str:
    """What to do when the web unit's role lacks `right`; a Hub warning, at most one per REFUSAL_EVENT_GAP."""
    from ..station.page import catalogue_text

    cure = catalogue_text(
        "ent_web_unit_right_missing",
        "Set the web unit's role back to device-web on the Hub: sudo {command} enterprise devices --role web=device-web",
    )
    now = time.monotonic()
    if _web_right_warned[0] is None or now - _web_right_warned[0] >= REFUSAL_EVENT_GAP:
        _web_right_warned[0] = now
        log.warning("the web unit is refused because its role lacks the right %s. %s", right, cure)
    return cure


async def _handle_device_auth(request: Request, fn, device: str, scope: str, path: str):
    try:
        denied_scope = await _check_device_scope(request, device, scope, path)
        if denied_scope is not None:
            return denied_scope
        caller, dev_principal = await run_in_threadpool(
            _device_caller, device, scope, request.headers.get(READER_HEADER, "").strip()[:64]
        )
        authz_caller = {**caller, "scope": scope, "paired": True} if caller is not None else {"type": "device", "id": device, "scope": scope, "paired": True}
        denied_authz = await _check_custom_authz(authz_caller, denied_status=403)
        if denied_authz is not None:
            return denied_authz
        if caller is not None:
            from .. import enterprise

            if await run_in_threadpool(enterprise.rbac.is_admin_role, caller["role"]):
                if f"{caller['kind']}_role" in enterprise.policy.NO_ADMIN_DEVICE_ROLE_KEYS:
                    await run_in_threadpool(
                        _emit_auth_denied, path, request.method, "non_admin_device_role", {"type": "device", "id": device}
                    )
                    return _err(403, "forbidden", "this device's role is administrator-class, which its kind may not hold")
                denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
                if denied_ip is not None:
                    return denied_ip
            # full rights only: not Home Assistant, not PC sync, and not a pairing that only removes itself
            elif (caller["kind"] == "legacy" and scope != pairing.PC_SYNC_SCOPE
                  and not (request.method == "DELETE" and path == "/api/pair")):
                denied_ip = await run_in_threadpool(_unsigned_address_denied, request)
                if denied_ip is not None:
                    return denied_ip
            denied = await run_in_threadpool(_rbac_denied, caller, request.method, path)
            # Forgetting this authenticated pairing does not administer other devices.
            self_unpair = request.method == "DELETE" and path == "/api/pair" and denied == "devices.paired"
            if denied is not None and not self_unpair:
                await run_in_threadpool(_emit_auth_denied, path, request.method, denied, {"type": "device", "id": device})
                message = f"permission denied: {denied} required"
                if denied == "devices.alerts" and caller.get("kind") == "web":
                    message = f"{message}. {await run_in_threadpool(_web_right_cure, denied)}"
                return _err(403, "forbidden", message)
            request.state.rbac_caller = caller
            request.state.principal = dev_principal
    except Exception as exc:
        # A paired device can hit the policy store before health_get. Keep the recovery action
        # if the missing mode record forced that lookup on a Hub with no Enterprise database.
        if path == "/api/health" and request.method in ("GET", "HEAD"):
            from ..enterprise.store.errors import StoreUnavailable
            if isinstance(exc, (StoreUnavailable, datastore_mode.DatastoreRefused)):
                mode = await run_in_threadpool(datastore_mode.health_fields)
                if mode["state"] != "ok":
                    code = datastore_mode.REFUSAL_CODE
                    response = _err(503, code, mode["message"], code=code, mode=mode["mode"], reason=mode["reason"],
                                    action=mode["action"], datastore=mode)
                    response.headers["Cache-Control"] = "no-store"
                    return response
        raise
    request.state.device = device
    # Only the native paired-token path establishes this identity. User,
    # service account and custom provider callers cannot impersonate it.
    request.state.paired_device_scope = scope
    request.state.paired_device_id = device
    actor = {"type": "device", "id": device}
    if request.method not in _SAFE_METHODS:
        actor["name"] = functools.partial(_actor_name, actor, device)
    with event_sink.acting(actor):
        return await fn(request)


async def _handle_service_account_auth(request: Request, fn, raw_tok: str, path: str, *, pc_sync: bool = False):
    from .. import enterprise
    from ..enterprise.auth import signin

    client_ip = await run_in_threadpool(_client_address, request)
    sa, sa_principal, reason = await run_in_threadpool(_check_service_account_token, raw_tok, client_ip)
    if sa is None:
        # RTA-X0176 (decision 3A): the cause goes to the log and the audit event only; every caller gets v0.8.2's answer.
        # Throttled per address and reason; the event is written after the answer went out, so its cost shows in no
        # answer's timing
        refused = _err(401, "unauthorized", "invalid or revoked service account token")
        event_ip = _peer_ip(client_ip)
        held = _refusal_due(event_ip, reason)
        if held is None:
            log.debug("refused service account token from %s held back (reason: %s)", event_ip or "?", reason)
            return refused
        log_refused(request, f"an unknown or revoked service account token (reason: {reason}"
                             + (f", {held} more held back" if held else "") + ")")
        refused.background = BackgroundTask(run_in_threadpool, _emit_service_account_refused, event_ip, reason, held)
        return refused
    sa_user = {**sa, "type": sa.get("type") or "service", "username": sa.get("name") or sa["id"]}
    denied_authz = await _check_custom_authz(sa_user, denied_status=403)
    if denied_authz is not None:
        return denied_authz
    if (sa_principal is not None and sa_principal.admin_class) or await run_in_threadpool(
        enterprise.rbac.is_admin_role, sa.get("role", "")
    ):
        denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
        if denied_ip is not None:
            return denied_ip
    if path.startswith(WEB_ONLY_PREFIX) or path in _WEB_ONLY_PATH_SET:
        return _err(403, "forbidden", "this route is for the web unit only")
    request.state.rbac_caller = sa_user
    request.state.principal = sa_principal
    actor = {"type": "service", "id": sa["id"], "name": sa["name"]}
    denied = await run_in_threadpool(_rbac_denied, sa_user, request.method, path)
    if denied is not None:
        await run_in_threadpool(_emit_auth_denied, path, request.method, denied, actor)
        return _err(403, "forbidden", f"permission denied: {denied} required")
    step_up = await run_in_threadpool(_step_up_denied, sa_principal, request.method, path)
    if step_up is not None:
        return JSONResponse(signin.step_up_body(step_up), status_code=403, headers={"Cache-Control": "no-store"})
    if pc_sync:
        return _pc_login()
    request.state.user = sa_user
    request.state.device = f"service:{sa['id']}"
    request.state.token = raw_tok
    with event_sink.acting(actor):
        return await fn(request)


async def _handle_user_auth(request: Request, fn, raw_tok: str, path: str, *, pc_sync: bool = False):
    from .. import enterprise
    from ..enterprise.auth import restrictions as ent_restrictions
    from ..enterprise.auth import signin

    user, principal, err_code = await run_in_threadpool(_verify_enterprise_token, raw_tok)
    if err_code == "session_expired":
        return JSONResponse(
            {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
            status_code=401,
        )
    if user is None:
        if pc_sync:
            return _pc_repair()
        log_refused(request, "an unknown or revoked token")
        return _err(401, "unauthorized", "pair this phone with the server first (missing or revoked token)")
    denied_authz = await _check_custom_authz({**user, "type": user.get("type") or "user"}, denied_status=403)
    if denied_authz is not None:
        return denied_authz
    if (principal is not None and principal.admin_class) or await run_in_threadpool(
        enterprise.rbac.is_admin_role, user.get("role", "")
    ):
        denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
        if denied_ip is not None:
            return denied_ip
    restr = principal.restrictions if principal is not None else tuple(user.get("restrictions") or ())
    if restr and not ent_restrictions.allowed_during_restriction("api", request.method, path, restr):
        code = ent_restrictions.denial_code(restr)
        if code == "must_change_password":
            return _err(403, "password_change_required", "password change required")
        if code == "mfa_enroll_required":
            return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, status_code=403)
        return JSONResponse({"error": code, code: True}, status_code=403)
    if (path.startswith(WEB_ONLY_PREFIX) or path in _WEB_ONLY_PATH_SET) and not await run_in_threadpool(
            _web_unit_add_for_person, request):
        return _err(403, "forbidden", "this route is for the web unit only")
    actor = {"type": "user", "id": user["id"], "name": user["username"]}
    request.state.rbac_caller = user
    request.state.principal = principal
    denied = await run_in_threadpool(_rbac_denied, user, request.method, path)
    if denied is not None:
        await run_in_threadpool(_emit_auth_denied, path, request.method, denied, actor)
        return _err(403, "forbidden", f"permission denied: {denied} required")
    step_up = await run_in_threadpool(_step_up_denied, principal, request.method, path)
    if step_up is not None:
        return JSONResponse(signin.step_up_body(step_up), status_code=403, headers={"Cache-Control": "no-store"})
    request.state.user = user
    if pc_sync:
        device, device_denied = await _pc_user_device(request, str(user.get("session_id") or ""))
        if device_denied is not None:
            return device_denied
        request.state.device = device
    else:
        request.state.device = f"user:{user['id']}"
    request.state.token = raw_tok
    with event_sink.acting(actor):
        return await fn(request)


async def _handle_provider_auth(request: Request, fn, caller: dict, path: str, *, pc_sync: bool = False):
    from .. import enterprise
    from ..enterprise.auth import restrictions as ent_restrictions
    from ..enterprise.auth import signin

    ctype = caller.get("type") or "user"
    cid = str(caller.get("id") or "")
    role = str(caller.get("role") or "")
    principal = caller.get("principal")
    ent_on = _auth_on()
    if (principal is not None and getattr(principal, "admin_class", False)) or (
        ent_on and role and await run_in_threadpool(enterprise.rbac.is_admin_role, role)
    ):
        if ctype == "device":
            await run_in_threadpool(
                _emit_auth_denied, path, request.method, "non_admin_device_role", {"type": ctype, "id": cid}
            )
            return _err(403, "forbidden", "this device's role is administrator-class, which its kind may not hold")
        denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
        if denied_ip is not None:
            return denied_ip
    restr = getattr(principal, "restrictions", None) if principal is not None else tuple(caller.get("restrictions") or ())
    if restr and not ent_restrictions.allowed_during_restriction("api", request.method, path, restr):
        code = ent_restrictions.denial_code(restr)
        if code == "must_change_password":
            return _err(403, "password_change_required", "password change required")
        if code == "mfa_enroll_required":
            return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, status_code=403)
        return JSONResponse({"error": code, code: True}, status_code=403)
    if ctype != "device" and (path.startswith(WEB_ONLY_PREFIX) or path in _WEB_ONLY_PATH_SET):
        return _err(403, "forbidden", "this route is for the web unit only")
    actor = {"type": ctype, "id": cid, "name": caller.get("username") or caller.get("name") or cid}
    request.state.rbac_caller = caller
    request.state.principal = principal
    if ent_on:
        denied = await run_in_threadpool(_rbac_denied, caller, request.method, path)
        if denied is not None:
            await run_in_threadpool(_emit_auth_denied, path, request.method, denied, actor)
            return _err(403, "forbidden", f"permission denied: {denied} required")
    if ent_on and principal is not None:
        step_up = await run_in_threadpool(_step_up_denied, principal, request.method, path)
        if step_up is not None:
            return JSONResponse(signin.step_up_body(step_up), status_code=403, headers={"Cache-Control": "no-store"})
    request.state.user = None if ctype == "device" else caller
    if pc_sync:
        if ctype != "user":
            return _pc_repair()
        device, device_denied = await _pc_user_device(request, "")
        if device_denied is not None:
            return device_denied
        request.state.device = device
    else:
        request.state.device = caller.get("device") or (cid if ctype == "device" else f"{ctype}:{cid}" if cid else ctype)
    with event_sink.acting(actor):
        return await fn(request)


STATUS_PATH = "/api/datastore-status"  # the one route that answers when no sign-in can be read
_status_lookups = datastore_status.Lookups()  # the sign-in lookups of the status requests, one at a time


async def _status_answer(request: Request, sign_in):
    """The status with the caller's rights, or what /api/ready tells anyone when they cannot be read (D741). No worker
    waits for the database longer than the readiness check does."""
    from .. import readiness
    from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable

    def told(body):
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def public(ready=readiness.probe):
        return told(await run_in_threadpool(datastore_status.withheld, ready))

    async def answer():
        body = await run_in_threadpool(datastore_status.blocked, readiness.probe)
        if body:
            return told(body)
        try:
            said, response = await _status_lookups.look(request, sign_in)
            if said == "silent":
                return await public(datastore_status.silent)
            if said == "answer" and response.status_code != 503:
                return response
        except (StoreUnavailable, RoleCheckError, SchemaIncompatibleError, datastore_mode.DatastoreRefused):
            said = "answer"
        if said == "answer":
            _status_lookups.failed = time.monotonic()
        return await public()

    return await datastore_status.limited(request, answer(), lambda: told(
        datastore_status.withheld(functools.partial(datastore_status.silent, wait=False))))


def stream_still(request: Request):
    """The check a long answer repeats to learn whether the proof that opened it still holds, called in a thread.
    None for a caller without one the Hub can ask again (a custom sign-in provider)."""
    if getattr(request.state, "paired_device_id", None) is not None:
        device_token = request.headers.get("authorization", "").partition(" ")[2].strip()
        return lambda: pairing.authorize(device_token) is not None    # an open stream counts as use
    token = getattr(request.state, "token", None)
    if not token:
        return None
    if token.startswith("fka_"):
        return lambda: _check_service_account_token(token, _client_address(request))[0] is not None
    return lambda: _verify_enterprise_token(token, touch=False)[0] is not None


def _authed(handler):
    async def fn(request: Request):
        rights_read = getattr(request.state, "rights_read", None)    # only a status request has one
        if rights_read is not None and not rights_read():
            return Response(status_code=503)                         # this caller has been answered
        await run_in_threadpool(datastore_mode.refuse_damaged_modules)
        return await handler(request)

    async def sign_in(request: Request):
        providers = get_providers()
        path = request.scope["path"]
        sync_route = path in _PC_SYNC_PATHS
        pc_sync = sync_route and await run_in_threadpool(_pc_multiuser)
        if not isinstance(providers.auth, DefaultAuthProvider):
            caller = await run_in_threadpool(providers.auth.authenticate_request, request)
            if caller is not None:
                denied_authz = await _check_custom_authz(caller, denied_status=403)
                if denied_authz is not None:
                    return denied_authz
                provider_sync = pc_sync or (
                    sync_route and caller.get("type") != "device" and _auth_on()
                )
                return await _handle_provider_auth(request, fn, caller, path, pc_sync=provider_sync)
        header = request.headers.get("authorization", "")
        scheme, _, tok = header.partition(" ")
        raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else None
        got = None
        if raw_tok:
            got = await run_in_threadpool(pairing.authorize, raw_tok, request.headers.get("x-spoolwarden-client"))
        if got is not None:
            if pc_sync:
                # A pairing confirmation reveals only the verified device ID and
                # sign-in requirement. All actual sync work needs both proofs.
                if got[1] != pairing.PC_SYNC_SCOPE:
                    from ..profiles import builds

                    if got[1] is not None or got[0] != await run_in_threadpool(builds.owner):
                        return _pc_repair()
                if _pc_pairing_probe(request):
                    denied = await _pc_device_denied(got)
                    if denied is not None:
                        return denied
                    await run_in_threadpool(datastore_mode.refuse_damaged_modules)
                    return JSONResponse({"you": got[0], "login_required": True}, headers={"Cache-Control": "no-store"})
                return _pc_login()
            return await _handle_device_auth(request, fn, got[0], got[1], path)
        if raw_tok:
            if raw_tok.startswith("fka_"):
                return await _handle_service_account_auth(request, fn, raw_tok, path, pc_sync=pc_sync)
            return await _handle_user_auth(request, fn, raw_tok, path, pc_sync=sync_route)
        if pc_sync:
            return _pc_repair()
        if sync_route:      # RTA-X0215: a PC Sync route, words for the PC (the same 401 and body keys)
            return _err(401, "unauthorized", _PC_UNPAIRED)
        return _err(401, "unauthorized", "pair this phone with the server first (missing or revoked token)")

    @functools.wraps(handler)
    async def wrapper(request: Request):
        if request.method not in ("GET", "HEAD"):
            return await sign_in(request)
        with pairing.one_request():
            if (request.scope["path"] == STATUS_PATH
                    and request.headers.get("authorization", "").lower().startswith("bearer ")):
                return await _status_answer(request, sign_in)
            return await sign_in(request)

    return _handle(wrapper)


async def _json(request: Request, cap: int | None = None) -> dict:
    if cap is None:
        cap = getattr(getattr(request, "state", None), "body_limit", None) or http_body.DEFAULT_JSON_CAP
    try:
        return await http_body.read_json_object(request, int(cap))
    except http_body.BadBody as e:
        raise BadRequest(str(e)) from None


_KINDS = {bool: "true or false", float: "a number", int: "a whole number", str: "text"}  # what each optional body field kind must be, for the 400 message


def _opt(body: dict, key: str, kind: type, default=None):
    """Optional body field of ``kind`` (bool, float = any JSON number, int = a whole number, or str); None/absent
    gives ``default``. A JSON true/false is never taken for a number."""
    v = body.get(key)
    if v is None:
        return default
    if kind is float or kind is int:
        ok = isinstance(v, (int, float) if kind is float else int) and not isinstance(v, bool)
    else:
        ok = isinstance(v, kind)
    if not ok:
        raise BadRequest(f"{key} must be {_KINDS[kind]}", key)
    return v


def _apk_version() -> str | None:
    f = config.paths().opt / "app" / "version.txt"
    try:
        return f.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None
