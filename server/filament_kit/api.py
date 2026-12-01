"""HTTPS JSON API for the phone app.

Every route but /api/info, POST /api/pair and /app.apk needs `Authorization: Bearer <token>`; the intake station's token
(`pair --station`) reaches only /api/station/*, the web unit's only WEB_ROUTES (403 elsewhere). Errors are `{"error": <code>, "message": <text>}`;
tracebacks are logged here and never sent.
"""
from __future__ import annotations

import contextlib
import functools
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import (API_VERSION, __version__, address_texts, alerts_api, analytics, config, csv_io, demo, event_sink, events,
               health, hostaddr, hub_view, intake, intake_history, inventory, labels, modules, pairing, profiles_api,
               reader_corrections, reader_tokens, setup_page, station_flow, station_requests, storage, storage_api, tags, undo)
from . import audit_read, event_kinds
from .intake import CapReached, PhotoError, ReadCap, ReadError, RefundRefused
from .bridge import auto_slot, camera, family, hardware, loading, mapping, pending, registry, usage
from .bridge.klipper import discovery
from .bridge.connection import ACTIONS, DEVELOPER_MODE_REASON, Manager, NoReply, PrinterOffline, UnknownPrinter
from .bridge.slottest import NoStatus, PrinterBusy
from .bridge.models import camera_kind, model_name
from .inventory import AddFailed, TagConflict
from .profiles.errors import ProfileError
from .setup_console import languages_tab, voice_tab
from .spoolman import Spoolman, SpoolmanError
from .station_client import StationClient, StationUnreachable

log = logging.getLogger(__name__)

MAX_HINT = 2000
APK_TYPE = "application/vnd.android.package-archive"


class BadRequest(ValueError):
    """A refusal of the request; `field` names the body key when it is about that one field (an optional extra key of the
    reply, for a form to show the text beside the field)."""

    def __init__(self, message: str = "", field: str | None = None):
        super().__init__(message)
        self.field = field


def _err(status: int, error: str, message: str, **extra) -> JSONResponse:
    # `error` is positional so callers may also put a `code` key in the body (`_err(s, c, m, code=c)`)
    return JSONResponse({"error": error, "message": message, **extra}, status_code=status)


def _http_error(e: HTTPException) -> JSONResponse:
    code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "bad_request")
    log.debug("http error status=%d code=%s", e.status_code, code)
    return _err(e.status_code, code, str(e.detail))


def _db_unavailable_message() -> str:
    from .station.page import catalogue_text
    return catalogue_text(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    )


def _admins_local_only_message() -> str:
    from .station.page import catalogue_text
    return catalogue_text(
        "ent_auth_admins_local_only_denied",
        "Administrator accounts must sign in with a local account.",
    )


# the engine's refusal codes as POST /api/auth/mfa/verify has always answered them
_LEGACY_MFA_CODES = {
    "invalid_credentials": "invalid_mfa_code",
    "invalid_pending_ref": "invalid_mfa_token",
    "too_many_attempts": "invalid_mfa_token",
}


def _store_error_response(e: Exception) -> JSONResponse | None:
    """Translate PostgreSQL store and helper refusal exceptions (never 401 on DB outage)."""
    try:
        from .enterprise.store.errors import PermissionDenied, RoleCheckError, SchemaIncompatibleError, StoreUnavailable
    except ImportError:
        StoreUnavailable = SchemaIncompatibleError = RoleCheckError = PermissionDenied = ()  # type: ignore[assignment]
    try:
        from .enterprise.auth.helper_client import HelperRefused
    except ImportError:
        HelperRefused = ()  # type: ignore[assignment]
    if (StoreUnavailable and isinstance(e, StoreUnavailable)) or (RoleCheckError and isinstance(e, RoleCheckError)):
        resp = _err(503, "ent_db_unavailable", _db_unavailable_message(), code="ent_db_unavailable")
        resp.headers["Retry-After"] = "30"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    if SchemaIncompatibleError and isinstance(e, SchemaIncompatibleError):
        return _err(503, "schema_incompatible", str(e) or "Enterprise database schema is incompatible", code="schema_incompatible")
    if PermissionDenied and isinstance(e, PermissionDenied):
        return JSONResponse(
            {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
            status_code=401,
        )
    if HelperRefused and isinstance(e, HelperRefused):
        if e.status == 503:
            code = e.code or "ent_db_unavailable"
            msg = _db_unavailable_message() if code == "ent_db_unavailable" else (e.error or "service unavailable")
            return _err(503, code, msg, code=code)
        extra = dict(e.extra)
        code = e.code or ("rate_limited" if e.status == 429 else "forbidden")
        resp = _err(e.status, code, e.error or code, code=code, **extra)
        if e.status == 429 and extra.get("wait_s"):
            resp.headers["Retry-After"] = str(max(1, int(extra["wait_s"])))
        return resp
    return None


def _key_floor_refusal(principal, e: Exception) -> JSONResponse | None:
    """A database refusal (SQLSTATE 42501) of a service account's key that is short of an assurance floor, because
    `step_up.service_accounts_exempt` is off and a key counts as aal 1: 403 `step_up_unavailable`, as every other layer
    answers a key short of a floor (a key cannot step up). Access is unchanged; only the answer's code is. None for
    any other caller or error."""
    if principal is None or getattr(principal, "type", None) not in ("service", "service_account"):
        return None
    try:
        from .enterprise.store.errors import PermissionDenied
    except ImportError:
        return None
    if not isinstance(e, PermissionDenied):
        return None
    from . import enterprise
    from .enterprise.auth import policy_eval
    try:
        pol = enterprise.policy.load_policy()
    except Exception:  # noqa: BLE001 - no policy to read: the plain mapping answers
        return None
    if all(policy_eval.floor_ok(principal, f, pol) for f in ("manager", "auditor", "admin", "admin_function")):
        return None
    return _err(403, "step_up_unavailable", "this needs a stronger sign-in, which a service account cannot provide",
                code="step_up_unavailable")


def _to_response(e: Exception) -> JSONResponse:
    mapped = _store_error_response(e)
    if mapped is not None:
        return mapped
    from . import http_body
    if isinstance(e, http_body.BodyTooLarge):
        return _err(413, "too_large", http_body.too_large_text())
    if isinstance(e, http_body.BadBody):
        return _err(400, "bad_request", str(e))
    if isinstance(e, HTTPException):  # e.g. a malformed or oversized multipart body from request.form()
        return _http_error(e)
    if isinstance(e, demo.DemoError):      # a stop of the demo or disabled-in-enterprise (409), or a demo refusal (400)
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
    if isinstance(e, TagConflict):
        return _err(409, "tag_conflict", str(e), reason=e.reason, other_spool=e.other)
    if isinstance(e, inventory.NotCheckedOut):      # a return, or a home change, of a spool that is not checked out
        return _err(409, "not_checked_out", str(e))
    if isinstance(e, AddFailed):
        return _err(502, "spoolman_error", str(e), partial_spool_ids=e.partial.spool_ids)
    if isinstance(e, SpoolmanError):
        if e.status is None:
            return _err(503, "spoolman_unreachable",
                        "Spoolman is not reachable; check that the spoolman service is running")
        if e.status == 404:
            return _err(404, "not_found", f"not found in Spoolman: {e}")
        return _err(502, "spoolman_error", str(e))
    bridge = _bridge_error(e)
    if bridge is not None:
        return bridge
    if isinstance(e, ValueError):
        field = getattr(e, "field", None)
        problems = getattr(e, "problems", None)         # a refused add: every problem, with its item and field
        return _err(400, "bad_request", str(e), **({"field": field} if isinstance(field, str) else {}),
                    **({"problems": problems} if isinstance(problems, list) else {}))
    log.error("internal error", exc_info=e)
    return _err(500, "internal", "internal error")


OFFLINE = "the printer is offline; check that it is on and on the network"
CERT_CHANGED = camera.CERT_CHANGED   # one text for the API and the camera


def _bridge_error(e: Exception) -> JSONResponse | None:
    """Slot mapping, loading and usage errors (route-contract.md); None for anything else."""
    if isinstance(e, auto_slot.AutoError):
        return _err(e.status, e.code, e.message)
    if isinstance(e, usage.UsageError):
        return _err(e.status, e.code, str(e))
    if isinstance(e, mapping.AlreadyRunning):   # also LoadRunning: a load is writing to the printer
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
        return _err(409, "recorded_by_moonraker", "Moonraker recorded this usage in Spoolman; correct it in "
                    "Spoolman (the kit cannot undo it)")
    return None


def _module_off(module: str) -> JSONResponse:
    return _err(409, "module_off", f"the {module} module is turned off on this server", module=module)


def _gated(routes: list[Route], module: str, on: frozenset[str]) -> list[Route]:
    """`routes` as they are when `module` is on; otherwise the same paths and methods, each answering 409
    `module_off` (after the usual token check, so an unpaired caller still gets 401)."""
    if module in on:
        return routes

    @_authed
    async def off(request: Request):
        return _module_off(module)
    return [Route(r.path, off, methods=sorted(r.methods or ())) for r in routes]


def _handle(fn):
    @functools.wraps(fn)
    async def wrapper(request: Request):
        try:
            return await fn(request)
        except Exception as e:  # noqa: BLE001 - every failure becomes a JSON error
            await run_in_threadpool(_emit_store_refusal, request, e)
            refused = await run_in_threadpool(_key_floor_refusal, getattr(request.state, "principal", None), e)
            return refused if refused is not None else _to_response(e)
    return wrapper


def _emit_store_refusal(request: Request, e: Exception) -> None:
    """A request the database refused (store PermissionDenied, SQLSTATE 42501) is an `auth.denied` naming the caller the
    request was checked as, like a refusal of the Kit API's own checks."""
    try:
        from .enterprise.store.errors import PermissionDenied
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


STATION_PREFIX = "/api/station/"  # all a `pair --station` token may call (and /api/info, which needs none)
# All the web unit's token may call: exact method and route, because /api/printers/... mixes what its pages use with
# registry writes. A new route is refused until it is listed here. test_web_token_scope.py holds this to the app's
# routes and to what filament_kit/web calls.
WEB_ROUTES = (
    ("POST", "/api/auth/approver"),     # is a connector grant's approver still an administrator (F-069)
    ("GET", "/api/printers"),
    ("POST", "/api/printers"),
    ("POST", "/api/printers/scan"),     # the web app's Add printer search
    ("POST", "/api/printers/test"),     # test a Klipper printer before adding (under printer_changes)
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
    ("POST", "/api/intake/cap/take"),
    ("POST", "/api/intake/cap/refund"),
    ("GET", "/api/intake/orders"),
    ("GET", "/api/intake/share-corrections"),
    ("GET", "/api/library/local"),
    ("POST", "/api/library/local/form"),
    ("DELETE", "/api/library/local/{id}"),
    ("POST", "/api/readers/web/seen"),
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
    ("GET", "/api/analytics"),
    ("GET", "/api/export/{set}.csv"),
    ("GET", "/api/hub"),
    ("GET", "/api/languages"),
    ("GET", "/api/strings/{name}"),
    ("GET", "/api/voice"),
    ("GET", "/api/spools/{id:int}/label.svg"),
    ("POST", "/api/spools/{id}/return"),    # the web app's Return (the spool-change rule: no printer switch)
)
_WEB_MATCH = {(m, re.compile(re.sub(r"\{\w+(?::int)?\}", "[^/]+", re.sub(r"\{\w+:path\}", ".+", r)))) for m, r in WEB_ROUTES}
# The connector's spool writes, which go through the Hub (held to the web unit's role) only with the Enterprise module
# on (web/mcp_tools.py `via_hub`); with it off the connector writes Spoolman as before and these stay refused.
ENTERPRISE_WEB_ROUTES = (
    ("POST", "/api/intake/add"),            # add_spools
    ("POST", "/api/spools/{id:int}/link"),  # open_spool
)
_ENTERPRISE_WEB_MATCH = {(m, re.compile(re.sub(r"\{\w+(?::int)?\}", "[^/]+", r))) for m, r in ENTERPRISE_WEB_ROUTES}
HOME_WEB_ROUTES = (("PATCH", "/api/voice"), ("POST", "/api/voice/test"), ("PATCH", "/api/alerts"))
WEB_ONLY_PREFIX = "/api/profiles/web/"  # the web unit's preset writes: no phone or PC calls them
WEB_ONLY_PATHS = ("/api/events/web", "/api/readers/web/seen", "/api/auth/approver")   # the web unit's hand-over of its spool events and seen readers

VIEWER_ROUTES = (
    ("GET", "/api/info"),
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
    ("GET", "/api/analytics"),
)
def _compile_route_patterns(routes):
    return {(m, re.compile(re.sub(r"\{\w+\}", "[^/]+", re.sub(r"\{\w+:path\}", ".+", r)))) for m, r in routes}


_VIEWER_MATCH = _compile_route_patterns(VIEWER_ROUTES)
HA_CONTROL_ROUTES = frozenset(VIEWER_ROUTES) | {
    ("POST", "/api/printers/{id}/command"),
    ("POST", "/api/printers/{id}/slots/{label}/load"),
    ("POST", "/api/printers/{id}/slots/auto/load"),
    ("POST", "/api/printers/{id}/slots/{label}/unload"),
    ("POST", "/api/printers/{id}/slots/{label}/clear"),
}
_HA_CONTROL_MATCH = _compile_route_patterns(HA_CONTROL_ROUTES)


MAX_IMPORT_BYTES = 5 * 1024 * 1024      # a CSV import's body, as on the Hub page (setup_console/history_tab.py)


def _current_checks() -> list[dict]:
    """The Overview's rows as the health history knows them: `{key, group, text, state}`, redacted as `GET api/hub` does,
    so a check that never failed shows with its group. An empty list when the rows cannot be read: the history stands alone."""
    from . import redact, status
    try:
        cfg = config.load()
        known = redact.known_values(cfg)
        return [{"key": r.key, "group": r.group, "text": redact.text(r.text, known),
                 "state": "ok" if r.state == status.OK else "look"}
                for r in status.collect(cfg) if r.key and r.state in (status.OK, status.FAIL)]
    except Exception:  # noqa: BLE001 - the history is still worth showing
        log.exception("health: the current checks cannot be read")
        return []


def _device_name(device: str | None) -> str:
    """The paired device's name for a log or a history record (its id when it has none)."""
    if not device:
        return ""
    try:
        return next((d.get("name") or device for d in pairing.devices() if d.get("id") == device), device)
    except Exception:  # noqa: BLE001 - a name is a courtesy
        return device


def _is_intake_device(device: str) -> bool:
    """The token is the kit's own phone web app's pairing (INTAKE_DEVICE), not another web unit's."""
    try:
        return any(d["id"] == device and d["name"] == INTAKE_DEVICE for d in pairing.devices())
    except Exception:  # noqa: BLE001
        return False


def _actor_name(actor: dict, device: str) -> str:
    """The name of the device an event is written for, looked up when the first event is written (`event_sink.acting`).
    The command line's own pairing (CLI_DEVICE, the one `spoolwarden` asks this server with) writes as `cli`:
    the actor becomes {type: cli} here, before the event takes it. With Enterprise on it stays the device it is: the
    audit trail keeps actor `cli` for root's own writes, which the Hub cannot make."""
    name = _device_name(device)
    if name == CLI_DEVICE and not _enterprise_on():
        actor.pop("id", None)
        actor["type"] = "cli"
        return ""
    return name


def _enterprise_on() -> bool:
    """Whether the Enterprise module is on; a settings read that fails counts as on (its audit rules then apply)."""
    try:
        return "enterprise" in modules.enabled(config.load())
    except Exception:  # noqa: BLE001
        return True


def _web_may(method: str, path: str) -> bool:
    return any(m == method and rx.fullmatch(path) for m, rx in _WEB_MATCH)


def _enterprise_web_may(method: str, path: str) -> bool:
    return (any(m == method and rx.fullmatch(path) for m, rx in _ENTERPRISE_WEB_MATCH)
            and "enterprise" in modules.enabled(config.load()))


def _home_web_may(method: str, path: str) -> bool:
    return (method, path) in HOME_WEB_ROUTES


def _viewer_may(method: str, path: str) -> bool:
    return any(m == method and rx.fullmatch(path) for m, rx in _VIEWER_MATCH)


def _ha_control_may(method: str, path: str) -> bool:
    return any(m == method and rx.fullmatch(path) for m, rx in _HA_CONTROL_MATCH)


# The printer writes a web token may make (add, edit, forget). The kit's own phone web app (the built-in pairing
# INTAKE_DEVICE, home network only) always may; the web module's (its public address) only while the owner's switch
# "Allow printer changes from the public address" (config web.printer_changes) is on. The web module checks the same
# switch; this holds it even if that internet-facing process does not.
_PRINTER_WRITE = re.compile(r"/api/printers(?:/[^/]+)?")
PUBLIC_PRINTER_CHANGES_OFF = ("Printer changes from the public address are off. Turn on \"Allow printer changes from "
                              "the public address\" on the setup page (Settings, General), or use the page on the home "
                              "network.")


def _printer_write(method: str, path: str) -> bool:
    return ((method == "POST" and path in ("/api/printers", "/api/printers/test"))
            or (method in ("PATCH", "DELETE") and path != "/api/printers" and bool(_PRINTER_WRITE.fullmatch(path))))


def _web_printer_changes_ok(device: str) -> bool:
    if (config.load().get("web") or {}).get("printer_changes") is True:
        return True
    return any(d["id"] == device and d["name"] == INTAKE_DEVICE for d in pairing.devices())


def _enterprise_info(cfg: dict, on: frozenset[str], client=None) -> dict:
    """Enterprise auth capabilities for `GET /api/info`. `methods` comes from the same call as the anonymous factor
    list (`registry.first_factors`), named as sign-in methods (`registry.sign_in_method`), so the two always agree."""
    if "enterprise" not in on:
        return {"enabled": False, "login_required": False, "methods": []}
    from .enterprise import policy as ent_policy
    from .enterprise import store as ent_store
    from .enterprise.auth import registry
    from .enterprise.auth.types import ClientContext
    from .enterprise.store import break_glass
    from .enterprise.store.errors import StoreUnavailable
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
    from .enterprise.auth.types import Assurance, Principal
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


def _verify_enterprise_token(token: str) -> tuple[dict | None, object | None, str | None]:
    """Verify an Enterprise user Bearer token. Returns `(user, principal, None)` or `(None, None, error_code)`."""
    if "enterprise" not in modules.enabled(config.load()):
        return None, None, None
    from . import enterprise
    sess = enterprise.sessions.validate_session(token)
    if sess is None:
        # User tokens issued by enterprise.sessions are `fks_` / `fk_`; if a token was sent to an
        # enterprise-enabled Hub and failed pairing.authorize, treat expired/missing user sessions cleanly.
        return None, None, "session_expired" if token.startswith(("fks_", "fk_")) else "unauthorized"
    role_id = str(sess.get("role") or "")
    perms = enterprise.rbac.effective_permissions(role_id)
    principal = _principal_from_session(sess, perms)
    restrictions = list(principal.restrictions)
    return {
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
    }, principal, None


def _verify_service_account_token(token: str, client_ip: str) -> tuple[dict | None, object | None]:
    """Verify an Enterprise `fka_` service account Bearer token and resolve a Principal."""
    if "enterprise" not in modules.enabled(config.load()):
        return None, None
    from . import enterprise
    sa_mod = getattr(enterprise, "service_accounts", None)
    if sa_mod is None:
        try:
            from .enterprise import service_accounts as sa_mod
        except ImportError:
            return None, None
    from .enterprise.auth.types import inet_or_none
    # a client host that is no address (a name) is checked as no address: an allow-list then refuses it, and it
    # never reaches the database as one
    sa = sa_mod.verify_token(token, client_ip=inet_or_none(client_ip) or "")
    if sa is None:
        return None, None
    from .enterprise.auth.types import Principal
    role_id = str(sa.get("role") or "")
    perms = enterprise.rbac.effective_permissions(role_id) if role_id else {}
    principal = Principal.from_service_account(str(sa["id"]), role_id, perms)
    return sa, principal


_LEGACY_KINDS = ("legacy", "ha")    # pairings with no Enterprise role of their own: allowed or blocked together


def _device_kind(device: str | None, scope: str | None) -> str:
    """What a paired device is, for its role (policy section `devices`): "station", "web" (a web unit), "intake" (the
    kit's own phone web app, INTAKE_DEVICE), "cli" (the command line's own pairing, CLI_DEVICE), "ha" (Home
    Assistant), else "legacy" (a phone or PC paired as a device)."""
    if scope == "station":
        return "station"
    if scope in (pairing.VIEWER_ROLE, pairing.HA_CONTROL_ROLE):
        return "ha"
    name = next((d.get("name") for d in pairing.devices() if d.get("id") == device), None) if device else None
    if scope == "web":
        return "intake" if name == INTAKE_DEVICE else "web"
    if name == CLI_DEVICE:
        return "cli"
    if name == INTAKE_DEVICE:
        return "intake"
    return "legacy"


def _legacy_device_tokens_disabled(device: str | None = None, scope: str | None = None) -> bool:
    """True when Enterprise multi-user login refuses this device's token: a pairing with no role of its own (a phone
    or PC, Home Assistant) while `allow_legacy_device_tokens` is off, which is its default (policy.DEFAULTS)."""
    if "enterprise" not in modules.enabled(config.load()):
        return False
    from . import enterprise
    from .enterprise.store import break_glass
    from .enterprise.store.errors import StoreUnavailable
    try:
        toggles = enterprise.policy.load_policy().get("toggles") or {}
    except StoreUnavailable:
        if break_glass.is_active():
            return False
        raise
    if not (bool(toggles.get("multiuser_login")) and not bool(toggles.get("allow_legacy_device_tokens"))):
        return False
    return _device_kind(device, scope) in _LEGACY_KINDS


# The web unit names the Printer Station reader it calls for (web/reader.py): the call is then checked with the
# policy's reader role (devices.reader_role, E14), never more than the web unit's own scope allows.
READER_HEADER = "x-spoolwarden-reader"


def _device_caller(device: str, scope: str | None, reader: str = "") -> tuple[dict | None, object | None]:
    """Resolve a paired device token via `ctx.begin_device(kind)` to `(caller_dict, Principal)`."""
    if "enterprise" not in modules.enabled(config.load()):
        return None, None
    from . import enterprise
    from .enterprise import store as ent_store
    from .enterprise.auth.types import Principal
    from .enterprise.store import break_glass
    from .enterprise.store.errors import StoreUnavailable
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
        event_sink.emit(
            "auth.denied",
            {"type": "hub", "id": path},
            {"method": method, "path": path, "required": required},
            actor=actor,
        )
    except Exception:
        pass


WEB_UNIT_HOP = "x-spoolwarden-web-unit"   # the web unit's own token, on its administrator sign-in for a connector
APPROVAL_CLIENT = "mcp-approval"           # the `client` the web unit's approval sign-in names (web.app)
# the routes of that sign-in (web.app.hub_admin_approval): its login (with `client` = APPROVAL_CLIENT), the second
# factor, the check of the session it made and that session's end. The hop counts on these and nowhere else.
_WEB_UNIT_HOP_PATHS = frozenset({"/api/auth/login", "/api/auth/mfa/verify", "/api/auth/me", "/api/auth/logout"})


def _web_unit_hop_address(request: Request, *, client_type: str = "") -> str | None:
    """The approving browser's address, when the web unit signs an administrator in to approve a connector
    (web.app.hub_admin_check): a call from the loopback that carries the web unit's own pairing token in
    X-Spoolwarden-Web-Unit is one more trusted proxy hop for setup_page's one X-Forwarded-For walk
    (`_effective_client_ip`). "" (no address: refused) when the walk finds none; None for every other request,
    including every route outside that sign-in and a login that names another client (`client_type`)."""
    tok = request.headers.get(WEB_UNIT_HOP, "").strip()
    if not tok:
        return None
    path = request.url.path
    if path not in _WEB_UNIT_HOP_PATHS:
        return None
    if path == "/api/auth/login" and client_type != APPROVAL_CLIENT:
        return None
    from .setup_page import SetupPage
    try:
        peer = ipaddress.ip_address(SetupPage._ip(request))
    except ValueError:
        return None
    if getattr(peer, "ipv4_mapped", None):
        peer = peer.ipv4_mapped
    if not peer.is_loopback:
        return None
    got = pairing.authorize(tok)
    if got is None or got[1] != "web" or _device_kind(got[0], got[1]) != "web":
        return None
    return SetupPage._effective_client_ip(request, peer_trusted=True)


def _admin_allowlist_denied_global(request: Request) -> JSONResponse | None:
    if "enterprise" not in modules.enabled(config.load()):
        return None
    from . import enterprise
    from .setup_page import SetupPage
    pol = enterprise.policy.load_policy()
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
    if not SetupPage._admin_ip_allowed(request, allowlist):
        return _err(403, "admin_ip_denied", "admin IP not allowed")
    return None


async def _in_account_gate(login_gate, place, fn):
    """Run the engine call `fn` in a worker thread inside the account's `login_gate.account_gate` (waited for on the
    event loop, in the try's lane), sleeping an administrator's slow-down there first; a try the cheap refusal
    already answers, or one that names no account, runs at once. `login_gate.GateFull` is the caller's to answer."""
    if not place.name or place.refuse:
        return await run_in_threadpool(fn)
    async with login_gate.account_gate(place.name, place.network, lane=place.lane):
        if place.lane != "proven":   # a network that signed in before carries no account-wide slow-down
            await login_gate.slow_down(place.name, place.slow_down_s)
        return await run_in_threadpool(fn)


def _gate_full(resp: JSONResponse) -> JSONResponse:
    """A try refused because too many already wait for its account: the wrong-secret answer, plus when to retry."""
    from .enterprise import users as ent_users

    resp.headers["Retry-After"] = str(max(1, int(math.ceil(ent_users.ADMIN_TARPIT_CAP_S))))
    return resp


def _step_up_denied(principal, method: str, path: str) -> dict | None:
    """Check RBAC step-up requirement for a user's or a service account's Principal; returns denial payload or None.
    A key short of a floor (`step_up.service_accounts_exempt` off) gets `step_up_unavailable`."""
    if path.startswith("/api/auth/") or principal is None or getattr(principal, "type", None) not in (
        "user", "service", "service_account"
    ):
        return None
    from . import enterprise
    req = enterprise.rbac.route_permission(method, path)
    if req is None:
        return None
    fn_key, need_level = req
    from .enterprise.auth import signin
    pol = enterprise.policy.load_policy()
    return signin.step_up_requirement(fn_key, need_level, principal, pol)


_AUDIT_EVENT_PREFIXES = event_kinds.SECURITY_MATCH     # the security kinds (event_kinds.is_security), as prefixes


def _can_read_audit(request: Request) -> bool:
    """True if the caller may read security events (audit_read.may_read): a user or service account whose role holds
    `enterprise.audit` read, whatever the toggles; a paired device's token never (F-076)."""
    return audit_read.may_read(getattr(request.state, "user", None))


def _feed_caller(request: Request) -> "audit_read.Caller | None":
    """The verified context this request's event reads open in the database (audit_read.Caller): the user's session or
    the service account's token `_authed` verified, else the paired device's kind (`_device_caller`); None when the
    request has none (Enterprise off, or break-glass with the store down)."""
    tok = getattr(request.state, "token", None)
    if isinstance(tok, str) and tok and getattr(request.state, "user", None) is not None:
        if tok.startswith("fka_"):
            from .enterprise import service_accounts
            from .setup_page import SetupPage
            ip = service_accounts._normalize_client_ip(SetupPage._effective_client_ip(request))
            return audit_read.caller("service_account", tok, ip)
        return audit_read.caller("user", tok)
    rc = getattr(request.state, "rbac_caller", None)
    if isinstance(rc, dict) and rc.get("type") == "device" and rc.get("kind"):
        return audit_read.caller("device", f"{rc['kind']}_role")
    return None


def _rbac_denied(user: dict, method: str, path: str) -> str | None:
    """The kit API's one role decision, reached by every caller with a token (`_authed`): returns the permission name
    `user` lacks, else None. Enterprise user sessions and `fka_` service accounts are always checked, whatever the
    toggles; a paired device (`_device_caller`, type "device") while `multiuser_login` or `rbac` is on."""
    if path.startswith("/api/auth/"):
        return None
    from . import enterprise
    if user.get("type") == "device":
        toggles = enterprise.policy.get_toggles()
        if not (toggles.get("multiuser_login") or toggles.get("rbac")):
            return None
    req = enterprise.rbac.route_permission(method, path)
    if req is None:
        return "unmapped"
    fn_key, need_level = req
    if enterprise.rbac.allows(user.get("role", ""), fn_key, need_level):
        return None
    return fn_key


def _security_alerts_denied(request: Request, body) -> JSONResponse | None:
    """E8a: switching a security alert type (alerts_api.security_types) on or off is an administrator action. The
    caller's role must hold system.settings RW (an administrator-class right, so _authed has already held it to the
    admin allow-list); devices.alerts covers the other types only. Module off, or a device while neither RBAC nor
    multi-user login is on: as before."""
    from . import alerts_api
    caller = getattr(request.state, "rbac_caller", None)
    if caller is None or "enterprise" not in modules.enabled(config.load()):
        return None
    try:
        keys = alerts_api.security_changes(body)
    except alerts_api.AlertsRefused:
        return None                     # the save refuses the body itself
    if not keys:
        return None
    from . import enterprise
    if caller.get("type") == "device":
        toggles = enterprise.policy.get_toggles()
        if not (toggles.get("multiuser_login") or toggles.get("rbac")):
            return None
    if enterprise.rbac.allows(caller.get("role", ""), "system.settings", enterprise.rbac.RW):
        return None
    _emit_auth_denied(request.scope["path"], request.method, "system.settings",
                      {"type": caller.get("type") or "user", "id": caller.get("id") or ""})
    return _err(403, "forbidden", "permission denied: system.settings required to switch the security alerts "
                                  f"({', '.join(keys)})")


def _authed(fn):
    @functools.wraps(fn)
    async def wrapper(request: Request):
        header = request.headers.get("authorization", "")
        scheme, _, tok = header.partition(" ")
        raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else None
        got = None
        if raw_tok:
            got = await run_in_threadpool(pairing.authorize, raw_tok, request.headers.get("x-spoolwarden-client"))
        # the path the router matched, not the URL's raw text
        path = request.scope["path"]
        if got is not None:
            device, scope = got
            if await run_in_threadpool(_legacy_device_tokens_disabled, device, scope):
                return _err(403, "legacy_tokens_disabled", "Enterprise multi-user mode requires user authentication")
            if scope == "station" and not path.startswith(STATION_PREFIX):
                return _err(403, "forbidden", "the intake station's token is for the station's routes only")
            if (scope == "web" and not _web_may(request.method, path)
                    and not (_home_web_may(request.method, path) and await run_in_threadpool(_is_intake_device, device))
                    and not await run_in_threadpool(_enterprise_web_may, request.method, path)):
                return _err(403, "forbidden", "the web unit's token is for the web unit's routes only")
            if scope == pairing.VIEWER_ROLE and not _viewer_may(request.method, path):
                return _err(403, "forbidden", "a viewer token may only read Hub status, printers, spools and health")
            if scope == pairing.HA_CONTROL_ROLE and not _ha_control_may(request.method, path):
                return _err(403, "forbidden", "a Home Assistant control token may only read status and control printers")
            if (scope == "web" and _printer_write(request.method, path)
                    and not await run_in_threadpool(_web_printer_changes_ok, device)):
                return _err(403, "public_printer_changes_off", PUBLIC_PRINTER_CHANGES_OFF)
            if scope != "web" and (path.startswith(WEB_ONLY_PREFIX) or path in WEB_ONLY_PATHS):
                return _err(403, "forbidden", "this route is for the web unit only")
            caller, dev_principal = await run_in_threadpool(
                _device_caller, device, scope, request.headers.get(READER_HEADER, "").strip()[:64]
            )
            if caller is not None:
                from . import enterprise
                # an administrator-class role meets the admin allow-list whoever holds it (F-081): no device kind
                # and no device role is exempt (the built-in device roles hold nothing administrator-class, I17)
                if await run_in_threadpool(enterprise.rbac.is_admin_role, caller["role"]):
                    if f"{caller['kind']}_role" in enterprise.policy.NO_ADMIN_DEVICE_ROLE_KEYS:
                        # F-109 at use: such a device kind is never administrator-class, whatever made its role so
                        await run_in_threadpool(_emit_auth_denied, path, request.method, "non_admin_device_role",
                                                {"type": "device", "id": device})
                        return _err(403, "forbidden", "this device's role is administrator-class, which its kind "
                                                      "may not hold")
                    denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
                    if denied_ip is not None:
                        return denied_ip
                denied = await run_in_threadpool(_rbac_denied, caller, request.method, path)
                if denied is not None:
                    await run_in_threadpool(_emit_auth_denied, path, request.method, denied,
                                            {"type": "device", "id": device})
                    return _err(403, "forbidden", f"permission denied: {denied} required")
                request.state.rbac_caller = caller
                request.state.principal = dev_principal
            request.state.device = device
            # what this request changes is written as an event done by this device; only a change writes one
            # the name is looked up when an event is written, not for every request (pairing.devices() reads a file)
            actor = {"type": "device", "id": device}
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                actor["name"] = functools.partial(_actor_name, actor, device)
            with event_sink.acting(actor):
                return await fn(request)

        if raw_tok:
            if raw_tok.startswith("fka_"):
                from .setup_page import SetupPage
                client_ip = await run_in_threadpool(SetupPage._effective_client_ip, request)
                sa, sa_principal = await run_in_threadpool(_verify_service_account_token, raw_tok, client_ip)
                if sa is not None:
                    from . import enterprise
                    if (sa_principal is not None and sa_principal.admin_class) or await run_in_threadpool(
                        enterprise.rbac.is_admin_role, sa.get("role", "")
                    ):
                        denied_ip = await run_in_threadpool(_admin_allowlist_denied_global, request)
                        if denied_ip is not None:
                            return denied_ip
                    if path.startswith(WEB_ONLY_PREFIX) or path in WEB_ONLY_PATHS:
                        return _err(403, "forbidden", "this route is for the web unit only")
                    sa_user = {**sa, "type": sa.get("type") or "service", "username": sa.get("name") or sa["id"]}
                    request.state.rbac_caller = sa_user
                    request.state.principal = sa_principal
                    actor = {"type": "service", "id": sa["id"], "name": sa["name"]}
                    denied = await run_in_threadpool(_rbac_denied, sa_user, request.method, path)
                    if denied is not None:
                        await run_in_threadpool(_emit_auth_denied, path, request.method, denied, actor)
                        return _err(403, "forbidden", f"permission denied: {denied} required")
                    step_up = await run_in_threadpool(_step_up_denied, sa_principal, request.method, path)
                    if step_up is not None:
                        from .enterprise.auth import signin
                        return JSONResponse(signin.step_up_body(step_up), status_code=403,
                                            headers={"Cache-Control": "no-store"})
                    request.state.user = sa_user
                    request.state.device = f"service:{sa['id']}"
                    request.state.token = raw_tok
                    with event_sink.acting(actor):
                        return await fn(request)
                return _err(401, "unauthorized", "invalid or revoked service account token")
            user, principal, err_code = await run_in_threadpool(_verify_enterprise_token, raw_tok)
            if err_code == "session_expired":
                return JSONResponse(
                    {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
                    status_code=401,
                )
            if user is not None:
                from . import enterprise
                from .enterprise.auth import restrictions as ent_restrictions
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
                if path.startswith(WEB_ONLY_PREFIX) or path in WEB_ONLY_PATHS:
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
                    from .enterprise.auth import signin
                    return JSONResponse(signin.step_up_body(step_up), status_code=403,
                                        headers={"Cache-Control": "no-store"})
                request.state.user = user
                request.state.device = f"user:{user['id']}"
                request.state.token = raw_tok
                with event_sink.acting(actor):
                    return await fn(request)

        return _err(401, "unauthorized", "pair this phone with the server first (missing or revoked token)")
    return _handle(wrapper)


async def _json(request: Request) -> dict:
    from . import http_body
    try:
        return await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP)
    except http_body.BadBody as e:
        raise BadRequest(str(e)) from None


_KINDS = {bool: "true or false", float: "a number", str: "text"}


def _opt(body: dict, key: str, kind: type, default=None):
    """Optional body field of `kind` (bool, float = any JSON number, or str); None/absent gives `default`."""
    v = body.get(key)
    if v is None:
        return default
    if kind is float:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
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


# ---- printer routes --------------------------------------------------------------------------------------
FIRST_STATE_WAIT = 8.0  # seconds POST /api/printers waits for the first connection result


_UNSET = object()


def _printer_view(p: registry.Printer, printers, *, st=_UNSET) -> dict:
    """The public shape of a printer. Built field by field so the Access Code can never leak."""
    state = "not_configured"
    if p.configured:
        state = printers.state(p.serial)
        if state == "not_configured":  # configured, but the manager has no connection for it (yet)
            state = "offline"
    try:
        summary = printers.summary(p.serial)
    except Exception:  # noqa: BLE001 - one odd report must not fail the whole printer list
        log.exception("printer %s: cannot summarize its report", p.serial)
        summary = None
    if st is _UNSET:
        try:
            st = printers.status(p.serial) if hasattr(printers, "status") else None
        except Exception:  # noqa: BLE001 - one odd report must not fail the whole printer list
            log.exception("printer %s: cannot read its status", p.serial)
            st = None
    auto_possible = bool(st["auto_possible"]) if isinstance(st, dict) and "auto_possible" in st else auto_slot.is_auto_possible(st)
    auto = st["auto"] if isinstance(st, dict) and "auto" in st else auto_slot.default_store().active_view(p.serial)
    fam = getattr(p, "family", "bambu")
    view = {"id": p.serial, "name": registry.display_name(p), "model": p.model, "serial": p.serial, "ip": p.ip,
            "configured": p.configured, "state": state, "camera": {"kind": camera_kind(p.model)},
            "model_name": model_name(p.model),
            "summary": summary, "family": fam, "pinned": bool(p.cert_fp),   # a certificate is pinned, never which
            "auto_possible": auto_possible, "auto": auto}
    if fam == "klipper":
        kf = getattr(printers, "klipper", None)
        view["host"] = p.host
        view["verified"] = bool(kf.verified(p.serial)) if kf is not None else None
        view["camera"] = {"kind": kf.camera_kind(p.serial) if kf is not None else None}
        view["model_name"] = _klipper_model_name(p, kf)
    return view


def _klipper_model_name(p: registry.Printer, kf) -> str:
    """A Klipper printer's name from klipper_hardware.xml ("Sovol SV08 MAX"); the model text when nothing matched."""
    try:
        m = kf.model(p.serial)[0] if kf is not None else None
    except Exception:  # noqa: BLE001 - an unreadable detection must not fail the printer list
        m = None
    return m.name if m is not None and m.key != "generic" else (p.model or "").strip()


def _hardware_view() -> dict:
    """The printer hardware data files' state (`bambu_hardware.xml`, `klipper_hardware.xml`): errors = a refused
    override (the last good data stays in use), warnings = unknown elements/attributes that were ignored. Each entry
    names its file."""
    from .bridge.klipper import hardware as klipper_hardware
    out = {"errors": [], "warnings": []}
    for module in (hardware, klipper_hardware):
        try:
            hw = module.load()
        except Exception as e:  # noqa: BLE001 - the status must still answer
            log.exception("hardware data cannot be loaded")
            out["errors"].append(f"{type(e).__name__}: {e}")
            continue
        out["errors"] += hw.errors
        out["warnings"] += hw.warnings
    return out


PATCH_KEYS = frozenset({"name", "address", "port", "access_code", "api_key", "unpin"})
# What a paired device may not do alone: make the server send a secret it holds to a host the device
# names. A Bambu address change keeps the certificate pin, so the stored Access Code only goes to the same printer.
NEEDS_CODE_TO_UNPIN = ("trusting a new certificate needs the printer's Access Code in the same request "
                       "(access_code): the stored one is never sent to a certificate the kit hasn't seen")
NEEDS_CODE_TO_MOVE = ("this printer has no certificate pinned yet: give its Access Code (access_code) with the new "
                      "address, so the stored one is never sent to whatever answers there")
NEEDS_KEY_TO_MOVE = ("this printer has a Moonraker API key stored: give it (api_key, or \"\" to clear it) with the "
                     "new address or port, so the stored key is never sent to whatever answers there")


class _ModuleOffError(Exception):
    def __init__(self, fam: str):
        super().__init__(fam)
        self.family = fam


class _Conflict(Exception):
    pass


NOT_SEEN = "That printer hasn't been seen on the network yet"
HOST = re.compile(r"[A-Za-z0-9.:\[\]-]{1,253}")   # a host name, IPv4 or bracketed IPv6


def _printer_routes(printers) -> list[Route]:
    def known(serial: str) -> registry.Printer:
        p = registry.load().get(serial)
        if p is None:
            raise HTTPException(404, "no such printer")
        return p

    @_authed
    async def printer_list(request: Request):
        def build() -> list[dict]:
            return [_printer_view(p, printers) for p in registry.load().values()]
        return JSONResponse({"printers": await run_in_threadpool(build)})

    async def klipper_add(body: dict):
        from .setup_console.printers_tab import API_KEY, BAD_API_KEY
        host, name, port = body.get("host"), _opt(body, "name", str), _opt(body, "port", int, 7125)
        raw_key = body.get("api_key")
        if raw_key is not None and not isinstance(raw_key, str):
            raise BadRequest(BAD_API_KEY, "api_key")
        key = raw_key.strip() if isinstance(raw_key, str) else ""
        if key and not API_KEY.fullmatch(key):
            raise BadRequest(BAD_API_KEY, "api_key")
        if not isinstance(host, str) or not HOST.fullmatch(host.strip()):
            raise BadRequest("host is required: the Moonraker host name or address (letters, digits, . - :)", "host")
        if isinstance(port, bool) or not 1 <= port <= 65535:
            raise BadRequest("port must be between 1 and 65535", "port")

        def run() -> dict:
            try:
                p = discovery.add((name or "").strip() or host.strip(), host.strip(), port)
            except registry.DuplicatePrinter as e:
                raise BadRequest(str(e), "host") from None
            if key:
                registry.set_api_key(p.serial, key)
                p = registry.load().get(p.serial, p)
            printers.sync()
            printers.wait_settled(p.serial, FIRST_STATE_WAIT)
            return _printer_view(p, printers)
        return JSONResponse({"printer": await run_in_threadpool(run)})

    @_authed
    async def printer_add(request: Request):
        body = await _json(request)
        demo.stop()
        fam = body.get("family", "bambu")
        if fam == "klipper":
            return await klipper_add(body)
        if fam != "bambu":
            raise BadRequest("family must be bambu or klipper", "family")
        if "address" in body or "ip" in body:
            if family_off("bambu"):
                return _module_off("printers")
            from . import setup_page

            def run_by_address() -> dict:
                try:
                    res = setup_page.bambu_add_by_address({**body, "require_certificate": True}, allow_replace=False)
                except setup_page.Refused as e:
                    raise BadRequest(e.message, e.extra.get("field")) from None
                serial = res["serial"]
                printers.sync()
                printers.wait_settled(serial, FIRST_STATE_WAIT)
                return _printer_view(registry.load()[serial], printers)
            try:
                view = await run_in_threadpool(run_by_address)
            except setup_page.AlreadySetUpError:
                return _err(409, "exists", "this printer is already set up")
            return JSONResponse({"printer": view})
        serial, code = body.get("serial"), body.get("access_code")
        if not isinstance(serial, str) or not serial.strip():
            raise BadRequest("serial is required", "serial")
        if not isinstance(code, str) or not code.strip():
            raise BadRequest("access_code is required", "access_code")
        name = _opt(body, "name", str)
        serial, code = serial.strip(), code.strip()
        problem = registry.check_fields(serial, code)
        if problem:
            raise BadRequest(problem, "serial" if problem == registry.BAD_SERIAL else "access_code")

        def run() -> dict | None:
            old = registry.load().get(serial)
            if old is None or not old.ip:  # the Access Code would have nowhere to go
                raise HTTPException(404, NOT_SEEN)
            # a connected printer keeps its code; a wrong-code or offline one is re-keyed with the new one
            replace = old is not None and old.configured and printers.state(serial) != "connected"
            try:
                p = registry.set_code(serial, code, name, replace=replace)
            except registry.AlreadyConfigured:
                return None
            printers.sync()
            printers.wait_settled(serial, FIRST_STATE_WAIT)
            return _printer_view(p, printers)
        view = await run_in_threadpool(run)
        if view is None:
            return _err(409, "exists", "this printer is already set up")
        return JSONResponse({"printer": view})

    @_authed
    async def printer_get(request: Request):
        serial = request.path_params["id"]

        def build() -> dict:
            p = known(serial)
            st = printers.status(serial) if hasattr(printers, "status") else None
            pv = _printer_view(p, printers, st=st)
            return {"printer": pv, "status": st, "hardware": _hardware_view(), "auto": pv["auto"]}
        return JSONResponse(await run_in_threadpool(build))

    @_authed
    async def printer_command(request: Request):
        """`POST /api/printers/{id}/command {action}`. The success body nests the Manager's result inside the
        route's own envelope, and the app parses exactly this shape:

            {"ok": true,                      # the request reached the printer and it answered
             "reply": {"ok": <bool>,          # every reply said "success" (false: refused, see reply.reply)
                       "reply": {...}}}       # the printer's raw reply object (result, reason, err_code ...)

        Errors: 400 `bad_request` (unknown action), 404 `not_found`, 409 `printer_offline`, 504 `no_reply`."""
        serial = request.path_params["id"]
        action = (await _json(request)).get("action")
        if action not in ACTIONS:
            raise BadRequest("action must be one of: " + ", ".join(ACTIONS))
        device = request.state.device

        def run() -> dict:
            result = "ok"
            try:
                return printers.command(serial, action)
            except Exception as e:
                result = type(e).__name__
                raise
            finally:
                log.info("printer command device_id=%s serial=%s action=%s result=%s", device, serial, action, result)
        try:
            reply = await run_in_threadpool(run)
        except PrinterOffline:
            return _err(409, "printer_offline", "the printer is offline; check that it is on and on the network")
        except NoReply:
            return _err(504, "no_reply", "the printer did not answer in time")
        except UnknownPrinter:
            return _err(404, "not_found", "no such printer")
        except family.ModuleOff as e:
            return _module_off(e.family)
        return JSONResponse({"ok": True, "reply": reply})

    @_authed
    async def printer_scan(request: Request):
        """`POST /api/printers/scan {subnet?}`: the owner's Scan for Klipper printers (Moonraker on this machine's
        /24 unless a subnet is given). Found printers are listed unconfigured; add one with POST /api/printers."""
        body = await _json(request)
        subnet = _opt(body, "subnet", str)
        kf = getattr(printers, "klipper", None)
        if kf is None:
            return _module_off("klipper")
        try:
            found = await run_in_threadpool(kf.scan, subnet)
        except ValueError as e:
            raise BadRequest(str(e)) from None
        return JSONResponse({"found": found})

    test_lock = threading.Lock()
    last_test = [-setup_page.CHECK_GAP]

    @_authed
    async def printer_test(request: Request):
        """`POST /api/printers/test {family: "klipper", host, port?, api_key?}`: test a Klipper printer's Moonraker
        address before adding it; saves nothing."""
        from .bridge.klipper import moonraker
        from .setup_console.printers_tab import API_KEY, BAD_API_KEY, checked_address, port_of

        body = await _json(request)
        demo.stop()
        fam = body.get("family")
        if fam == "bambu":
            raise BadRequest("A Bambu Lab printer is tested when it is added.", "family")
        if fam != "klipper":
            raise BadRequest("family must be klipper", "family")
        if family_off("klipper"):
            return _module_off("klipper")
        raw_key = body.get("api_key")
        if raw_key is not None and not isinstance(raw_key, str):
            raise BadRequest(BAD_API_KEY, "api_key")
        key = raw_key.strip() if isinstance(raw_key, str) else ""
        if key and not API_KEY.fullmatch(key):
            raise BadRequest(BAD_API_KEY, "api_key")
        try:
            port = port_of(body)
            host, _, _ = await run_in_threadpool(checked_address, body, "host")
        except setup_page.Refused as e:
            raise BadRequest(e.message, e.extra.get("field")) from None

        with test_lock:
            now = time.monotonic()
            if now - last_test[0] < setup_page.CHECK_GAP:
                return _err(429, "rate_limited", f"wait {setup_page.CHECK_GAP:.0f} s between checks")
            last_test[0] = now

        def run() -> bool:
            try:
                info = moonraker.Moonraker(host, port, key).info()
            except moonraker.Unauthorized:
                raise BadRequest("Moonraker wants a valid API key", "api_key") from None
            except moonraker.MoonrakerError:
                return False
            return isinstance(info, dict) and isinstance(info.get("state"), str)

        return JSONResponse({"reachable": await run_in_threadpool(run)})

    def family_off(fam: str) -> bool:
        """True when `fam`'s module is off here (Printers holds None for it; a bare Manager is Bambu only)."""
        if isinstance(printers, family.Printers):
            return (printers.klipper if fam == "klipper" else printers.bambu) is None
        return fam == "klipper" and getattr(printers, "klipper", None) is None

    def editable(serial: str) -> registry.Printer:
        """The entry a PATCH or DELETE acts on: 404 when there is none; module_off when its family's module is off."""
        if not registry.SERIAL.fullmatch(serial):
            raise HTTPException(404, "no such printer")
        p = known(serial)
        if family_off(p.family):
            raise _ModuleOffError(p.family)
        return p

    def patch_checked(p: registry.Printer, body: dict) -> dict:
        """What a PATCH body asks for, every key checked against the printer's family before anything is written."""
        from .setup_console.printers_tab import API_KEY, BAD_API_KEY
        klipper = p.family == "klipper"
        want = {}
        if "name" in body:
            name = body["name"]
            if not isinstance(name, str) or len(name) > 64 or not name.isprintable() or not name.strip():
                raise BadRequest("give the printer a name (printable text, at most 64 characters)", "name")
            want["name"] = name.strip()
        if "access_code" in body:
            if klipper:
                raise BadRequest("a Klipper printer has no Access Code (a Moonraker API key instead, when it wants one)",
                                 "access_code")
            code = body["access_code"]
            code = code.strip() if isinstance(code, str) else ""
            if not registry.ACCESS_CODE.fullmatch(code):
                raise BadRequest(registry.BAD_ACCESS_CODE, "access_code")
            want["access_code"] = code
        if "unpin" in body:
            if klipper:
                raise BadRequest("unpin is for a Bambu printer", "unpin")
            if body["unpin"] is not True:
                raise BadRequest("unpin must be true", "unpin")
            if "access_code" not in body:      # the stored code never goes to a certificate it hasn't seen
                raise BadRequest(NEEDS_CODE_TO_UNPIN, "access_code")
            want["unpin"] = True
        if "api_key" in body:
            if not klipper:
                raise BadRequest("api_key is for a Klipper printer", "api_key")
            key = body["api_key"]
            key = key.strip() if isinstance(key, str) else None
            if key is None or (key and not API_KEY.fullmatch(key)):
                raise BadRequest(BAD_API_KEY, "api_key")
            want["api_key"] = key
        port = None
        if "port" in body:
            if not klipper:
                raise BadRequest("port is for a Klipper printer", "port")
            port = body["port"]
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise BadRequest("the port must be a number from 1 to 65535", "port")
        if "address" in body or port is not None:
            if "address" in body:
                host, problem, note = hostaddr.inspect(body["address"])
                if problem:
                    raise BadRequest(problem, "address")
            else:
                host, note = p.host, None
            if klipper:
                port = port if port is not None else p.port
                other = registry.klipper_at(registry.load(), host, port)
                if other is not None and other.serial != p.serial:
                    raise _Conflict(f"{registry.display_name(other)} is already at {host}:{port}")
                # Moonraker has no certificate pin, so a stored key would go to whatever answers there
                if p.api_key and "api_key" not in body:
                    raise BadRequest(NEEDS_KEY_TO_MOVE, "api_key")
            elif p.access_code and not p.cert_fp and "access_code" not in body:
                # the pin keeps the stored code with the same printer; with none pinned yet, the next leaf would be
                raise BadRequest(NEEDS_CODE_TO_MOVE, "access_code")
            want["address"] = (host, port, note)
        return want

    @_authed
    async def printer_patch(request: Request):
        """`PATCH /api/printers/{id}` {name?, address?, port?, access_code?, api_key?, unpin?}: what the setup page's
        printer routes do (rename, address, Access Code, API key, unpin), for a paired device. Every key is checked
        before anything is written. Reply: {printer, changed, note?}; after a connection change the reply waits up to
        FIRST_STATE_WAIT for the new connection's first result."""
        serial = request.path_params["id"]
        body = await _json(request)
        unknown = sorted(set(body) - PATCH_KEYS)
        if unknown:
            raise BadRequest("unknown key: " + ", ".join(unknown) + " (allowed: " + ", ".join(sorted(PATCH_KEYS)) + ")")
        if not body:
            raise BadRequest("nothing to change: give one or more of " + ", ".join(sorted(PATCH_KEYS)))
        device = request.state.device

        def run() -> dict:
            want = patch_checked(editable(serial), body)
            changed = []
            if "name" in want:
                registry.rename(serial, want["name"])
                changed.append("name")
            if "address" in want:
                host, port, _ = want["address"]
                registry.set_address(serial, host, port)
                changed += (["address"] if "address" in body else []) + (["port"] if "port" in body else [])
            if "access_code" in want:
                registry.set_code(serial, want["access_code"], replace=True)   # clears the pin, as adding again
                changed.append("access_code")
            if "api_key" in want:
                registry.set_api_key(serial, want["api_key"])
                changed.append("api_key")
            if "unpin" in want:
                registry.clear_pin(serial)
                changed.append("unpin")
            printers.sync()
            if set(changed) - {"name"}:
                printers.wait_settled(serial, FIRST_STATE_WAIT)
            out = {"printer": _printer_view(known(serial), printers), "changed": changed}
            note = want["address"][2] if "address" in want else None
            if note:
                out["note"] = note
            return out
        try:
            out = await run_in_threadpool(run)
        except _ModuleOffError as e:
            return _module_off("klipper" if e.family == "klipper" else "printers")
        except _Conflict as e:
            return _err(409, "exists", str(e), field="address")
        log.info("printer edit device_id=%s serial=%s changed=%s", device, serial, ",".join(out["changed"]))
        return JSONResponse(out)

    @_authed
    async def printer_delete(request: Request):
        """`DELETE /api/printers/{id}`: forget the printer (its registry entry and connection), as the setup page's
        Forget. Reply {ok, id}."""
        serial = request.path_params["id"]
        device = request.state.device

        def run() -> bool:
            editable(serial)
            gone = registry.remove(serial)
            if gone:
                auto_slot.default_store().drop_printer(serial)
            printers.sync()
            return gone
        try:
            gone = await run_in_threadpool(run)
        except _ModuleOffError as e:
            return _module_off("klipper" if e.family == "klipper" else "printers")
        if not gone:
            return _err(404, "not_found", "no such printer")
        log.info("printer forget device_id=%s serial=%s", device, serial)
        return JSONResponse({"ok": True, "id": serial})

    return [
        Route("/api/printers", printer_list),
        Route("/api/printers", printer_add, methods=["POST"]),
        Route("/api/printers/scan", printer_scan, methods=["POST"]),
        Route("/api/printers/test", printer_test, methods=["POST"]),
        Route("/api/printers/{id}", printer_get),
        Route("/api/printers/{id}", printer_patch, methods=["PATCH"]),
        Route("/api/printers/{id}", printer_delete, methods=["DELETE"]),
        Route("/api/printers/{id}/command", printer_command, methods=["POST"]),
    ]
# ---- end printer routes ----------------------------------------------------------------------------------


# ---- slot mapping, loading and usage routes (route-contract.md) ------------------------------------------
LABEL = re.compile(r"[A-Za-z0-9-]{1,16}")    # A1-D4, HT-A ..., Ext
MAX_DAYS = 366.0


def _bridge_routes(printers, mapper: mapping.Mapper, sm) -> list[Route]:
    def known(serial: str) -> registry.Printer:
        p = registry.load().get(serial)
        if p is None:
            raise UnknownPrinter(serial)
        return p

    def klipper_of(serial: str):
        """The Klipper family when `serial` is a Klipper printer, else None (a Bambu printer)."""
        p = registry.load().get(serial)
        if p is None or p.family != "klipper":
            return None
        kf = getattr(printers, "klipper", None)
        if kf is None:
            raise family.ModuleOff("klipper")
        return kf

    def bambu_only(serial: str) -> None:
        p = registry.load().get(serial)
        if p is not None and p.family == "klipper":
            raise family.NotSupported("slot mapping is for Bambu printers; a Klipper printer's slots are its "
                                      "tools or lanes")

    def label_of(request: Request) -> str:
        label = request.path_params["label"]
        if not LABEL.fullmatch(label):
            raise loading.NotFound(f"no slot {label!r}")
        return label

    def not_cert_changed(serial: str) -> None:
        if printers.state(serial) == "cert_changed":
            raise mapping.CertChanged(serial)

    def not_mapping(serial: str) -> None:
        """Slot mapping changes the slots (test colours, the calibration job): no load or unload meanwhile, also
        when `spoolwarden printer map` runs it in another process (dry runs too: the slots are in flux)."""
        if mapper.in_progress(serial):
            raise mapping.AlreadyRunning(serial)

    def sealed() -> str:
        return storage.current().sealed_location().name

    def audit(what: str, device, result: str, **fields) -> None:
        extra = " ".join(f"{k}={_safe(v)}" for k, v in fields.items())
        log.info("%s device_id=%s %s result=%s", what, device, extra, result)

    def audited(what: str, device, fn, **fields):
        result = "ok"
        try:
            return fn()
        except Exception as e:
            result = type(e).__name__
            raise
        finally:
            audit(what, device, result, **fields)

    def manual_call(what: str, fn, write: bool = True):
        """A manual-map step for the app: the same answers as on the setup page. A Klipper printer's session is the
        Klipper family's (bridge/klipper/manual.py), a Bambu printer's the mapper's (bridge/manual.py)."""
        from .bridge import manual

        def session_of(serial: str):
            kf = klipper_of(serial)
            return kf.manual if kf is not None else mapper.manual

        @_authed
        async def route(request: Request):
            serial = request.path_params["id"]
            body = await _json(request) if request.method == "POST" else {}
            try:
                out = await run_in_threadpool(lambda: fn(session_of(serial), serial, body))
            except manual.ManualError as e:
                return _err(e.status, e.code, str(e))
            if write:
                await run_in_threadpool(audit, f"manual map {what}", request.state.device, "ok", serial=serial)
            return JSONResponse(out)
        return route

    manual_routes = [
        ("start", "POST", lambda mm, s, b: mm.start(s)),
        ("", "GET", lambda mm, s, b: mm.view(s)),
        ("confirm", "POST", lambda mm, s, b: mm.confirm(s, b.get("session"), b.get("position"), b.get("reported"),
                                                         b.get("nozzle"), b.get("by_hand") is True)),
        ("skip", "POST", lambda mm, s, b: mm.skip(s, b.get("session"), b.get("position"))),
        ("stop", "POST", lambda mm, s, b: mm.stop(s, b.get("session"))),
        ("offer", "POST", lambda mm, s, b: mm.answer_offer(s, b.get("share") is True)),
    ]

    @_authed
    async def map_start(request: Request):
        demo.stop()
        serial = request.path_params["id"]
        await run_in_threadpool(bambu_only, serial)
        job = await run_in_threadpool(audited, "slot mapping", request.state.device,
                                      lambda: mapper.start(serial), serial=serial)
        return JSONResponse({"job_id": job}, status_code=202)

    @_authed
    async def map_stop(request: Request):
        """Stop a running slot mapping (the slots are put back first); `spoolwarden printer map` on Ctrl-C."""
        serial = request.path_params["id"]
        await run_in_threadpool(bambu_only, serial)
        await run_in_threadpool(audited, "slot mapping stopped", request.state.device, lambda: mapper.abort(serial, pending=False),
                                serial=serial)
        return JSONResponse({"ok": True})

    @_authed
    async def map_get(request: Request):
        serial = request.path_params["id"]

        def build() -> dict:
            known(serial)
            bambu_only(serial)
            return mapper.view(serial)
        return JSONResponse(await run_in_threadpool(build))

    @_authed
    async def map_report(request: Request):
        """The printer report (bridge/printer_report.py): an XML file with no owner data, for its owner to share."""
        serial = request.path_params["id"]

        def build() -> dict:
            known(serial)
            bambu_only(serial)
            r = mapper.report(serial)        # built from saved records when the printer can't be reached
            return {"name": r["name"], "xml": r["xml"], "live": r.get("live", True),
                    "saved_until": r.get("saved_until")}
        return JSONResponse(await run_in_threadpool(build))

    @_authed
    async def auto_load(request: Request):
        serial = request.path_params["id"]
        body = await _json(request)
        spool_id = body.get("spool_id")
        if not isinstance(spool_id, int) or isinstance(spool_id, bool):
            raise BadRequest("spool_id must be a whole number", "spool_id")
        dry = _opt(body, "dry_run", bool, True)

        def run() -> dict:
            known(serial)
            kf = klipper_of(serial)
            if kf is None:
                if isinstance(printers, family.Printers) and printers.bambu is None:
                    raise family.ModuleOff("printers")
                not_cert_changed(serial)
                not_mapping(serial)
            return auto_slot.default_store().start(printers, sm, serial, spool_id, dry=dry)
        return JSONResponse(await run_in_threadpool(audited, "auto load", request.state.device, run,
                                                    serial=serial, spool=spool_id, dry_run=dry))

    @_authed
    async def auto_choose(request: Request):
        serial = request.path_params["id"]
        body = await _json(request)
        slot = body.get("slot")
        if not isinstance(slot, str) or not slot.strip():
            raise BadRequest("slot is required", "slot")
        if auto_slot.is_reserved_label(slot):
            return _err(400, "invalid_slot", "'auto' is a reserved slot label")

        def run() -> dict:
            known(serial)
            kf = klipper_of(serial)
            if kf is None:
                if isinstance(printers, family.Printers) and printers.bambu is None:
                    raise family.ModuleOff("printers")
                not_cert_changed(serial)
                not_mapping(serial)
            try:
                return auto_slot.default_store().choose(printers, sm, serial, slot.strip())
            except loading.SlotWriteFailed as e:
                if printers.state(serial) == "needs_developer_mode" or DEVELOPER_MODE_REASON.search(str(e)):
                    raise _Refused("needs_developer_mode",
                                   f"{e}; turn on Developer Mode (LAN-only mode) on the printer and retry") from e
                raise _Refused("write_refused", str(e)) from e
        try:
            r = await run_in_threadpool(audited, "auto choose", request.state.device, run,
                                        serial=serial, slot=slot.strip())
        except _Refused as e:
            return _err(409, e.code, e.message)
        return JSONResponse(r)

    @_authed
    async def auto_cancel(request: Request):
        serial = request.path_params["id"]

        def run() -> dict:
            known(serial)
            return auto_slot.default_store().cancel(serial)
        return JSONResponse(await run_in_threadpool(audited, "auto cancel", request.state.device, run,
                                                    serial=serial))

    @_authed
    async def slot_load(request: Request):
        if auto_slot.is_reserved_label(request.path_params["label"]):
            return _err(400, "invalid_slot", "'auto' is a reserved slot label")
        serial, label = request.path_params["id"], label_of(request)
        body = await _json(request)
        spool_id = body.get("spool_id")
        if not isinstance(spool_id, int) or isinstance(spool_id, bool):
            raise BadRequest("spool_id must be a whole number")
        dry = _opt(body, "dry_run", bool, True)

        def run() -> dict:
            known(serial)
            kf = klipper_of(serial)
            if kf is not None:
                r = auto_slot.load_named_klipper(kf, sm, serial, label, spool_id, dry, sealed_location=sealed())
                return {**r, "confirmed": r.get("confirmed") if dry else bool(r.get("confirmed"))}
            not_cert_changed(serial)
            not_mapping(serial)
            try:
                r = pending.load_or_wait(printers, sm, serial, label, spool_id, dry, sealed_location=sealed())
            except loading.SlotWriteFailed as e:
                if printers.state(serial) == "needs_developer_mode" or DEVELOPER_MODE_REASON.search(str(e)):
                    raise _Refused("needs_developer_mode",
                                   f"{e}; turn on Developer Mode (LAN-only mode) on the printer and retry") from e
                raise _Refused("write_refused", str(e)) from e
            return {**r, "confirmed": bool(r.get("confirmed"))}
        try:
            r = await run_in_threadpool(audited, "slot load", request.state.device, run, serial=serial,
                                        slot=label, spool=spool_id, dry_run=dry)
        except _Refused as e:
            return _err(409, e.code, e.message)
        return JSONResponse(r)

    @_authed
    async def slot_unload(request: Request):
        if auto_slot.is_reserved_label(request.path_params["label"]):
            return _err(400, "invalid_slot", "'auto' is a reserved slot label")
        serial, label = request.path_params["id"], label_of(request)
        dry = _opt(await _json(request), "dry_run", bool, True)

        def run() -> dict:
            known(serial)
            kf = klipper_of(serial)
            if kf is not None:
                r = {**kf.unload(sm, serial, label, dry, sealed_location=sealed()), "waiting_ended": False}
            else:
                not_mapping(serial)
                r = pending.unload(printers, sm, serial, label, dry, sealed_location=sealed())
            first = next((m for m in r["moved_back"] if m["id"] == r["spool"].get("id")), None)
            return {**r, "location": first["location"] if first else r["spool"].get("location")}
        return JSONResponse(await run_in_threadpool(audited, "slot unload", request.state.device, run,
                                                    serial=serial, slot=label, dry_run=dry))

    @_authed
    async def slot_clear(request: Request):
        if auto_slot.is_reserved_label(request.path_params["label"]):
            return _err(400, "invalid_slot", "'auto' is a reserved slot label")
        serial, label = request.path_params["id"], label_of(request)
        dry = _opt(await _json(request), "dry_run", bool, True)

        def run() -> dict:
            known(serial)
            kf = klipper_of(serial)
            if kf is not None:
                return kf.clear(sm, serial, label, dry, sealed_location=sealed())
            not_mapping(serial)
            return pending.clear_slot(printers, sm, serial, label, dry, sealed_location=sealed())
        return JSONResponse(await run_in_threadpool(audited, "slot clear", request.state.device, run,
                                                    serial=serial, slot=label, dry_run=dry))

    @_authed
    async def usage_list(request: Request):
        serial = request.path_params["id"]
        by = request.query_params.get("by") or None
        if by is not None and by != "month":
            raise BadRequest("by must be 'month'", "by")
        default_days = MAX_DAYS if by == "month" else usage.UNDO_DAYS
        raw = request.query_params.get("days", str(default_days))
        try:
            days = float(raw)
        except ValueError:
            raise BadRequest("days must be a number") from None
        if not math.isfinite(days) or not 0 <= days <= MAX_DAYS:
            raise BadRequest(f"days must be between 0 and {MAX_DAYS:g}")

        def build() -> dict:
            known(serial)
            kf = klipper_of(serial)
            got = kf.usage(serial, days) if kf is not None else usage.entries(serial, days)
            if by == "month":
                return {"months": usage.by_month(got)}
            return {"entries": inventory.with_spools(got, sm)}
        return JSONResponse(await run_in_threadpool(build))

    @_authed
    async def usage_undo(request: Request):
        entry_id = request.path_params["entry_id"]
        if family.is_klipper_entry(entry_id):
            raise family.RecordedByMoonraker(entry_id)
        e = await run_in_threadpool(audited, "usage undo", request.state.device,
                                    lambda: usage.undo(entry_id, sm), entry=entry_id)
        return JSONResponse({"entry": e})

    return [
        Route("/api/printers/{id}/map", map_start, methods=["POST"]),
        Route("/api/printers/{id}/map", map_get),
        Route("/api/printers/{id}/map/stop", map_stop, methods=["POST"]),
        *[Route("/api/printers/{id}/manual-map" + (f"/{name}" if name else ""),
                manual_call(name or "view", fn, write=method == "POST"), methods=[method])
          for name, method, fn in manual_routes],
        Route("/api/printers/{id}/report", map_report, methods=["POST"]),
        Route("/api/printers/{id}/slots/auto/load", auto_load, methods=["POST"]),
        Route("/api/printers/{id}/auto/choose", auto_choose, methods=["POST"]),
        Route("/api/printers/{id}/auto/cancel", auto_cancel, methods=["POST"]),
        Route("/api/printers/{id}/slots/{label}/load", slot_load, methods=["POST"]),
        Route("/api/printers/{id}/slots/{label}/unload", slot_unload, methods=["POST"]),
        Route("/api/printers/{id}/slots/{label}/clear", slot_clear, methods=["POST"]),
        Route("/api/printers/{id}/usage", usage_list),
        Route("/api/usage/{entry_id}/undo", usage_undo, methods=["POST"]),
    ]


def _safe(v) -> str:
    """A path value for a log line: as is when it is plain (serials, labels, entry ids), else a placeholder."""
    s = str(v)
    return s if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", s) else "<invalid>"


class _Refused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message
# ---- end slot mapping, loading and usage routes ----------------------------------------------------------


from .web.slots import CLI_DEVICE, INTAKE_DEVICE  # noqa: E402  (the kit's own pairings; no mcp import)
INTAKE_TOKEN = "intake_kit_token"       # in the state folder: the kit server's own phone web app's pairing


def _intake_web_app(cfg: dict, sm: Spoolman, claude, hosts=None) -> list:
    """The phone web app at /intake, served by the kit server itself on the home network (the user's decision,
    2026-11-09: part of the main software, no module needed). The same app as the web unit's, on the same rules:
    home network only, the setup page's Host rule, the page's own Origin on every POST. It calls this server's API
    over the loopback with its own pairing (device INTAKE_DEVICE, the web role), as the web unit does with its own.
    No push alerts here: the web unit sends those when it is on."""
    from . import web_access
    from .web import mcp_tools, slots
    from .web.intake_app import IntakeApp
    from .web.reader import Reader
    kit =slots.KitApi(token_file=config.paths().state / INTAKE_TOKEN, device=INTAKE_DEVICE, role=web_access.WEB_ROLE)
    tools = mcp_tools.Tools(sm, kit_api=kit, kit_writes=True)
    lan_cidrs = (cfg.get("web") or {}).get("lan") or []
    # the Tag Reader's API (web/reader.py) on this listener too: a reader talks to the Hub on the home network, whether
    # or not Remote access (the web unit) is installed. Same handlers, same reader token and home-network checks, and
    # the same kit calls through the loopback pairing above.
    return [*IntakeApp(tools, public_url=None, lan_cidrs=lan_cidrs, claude=claude, kit_api=kit, push=False,
                       host_ok=lambda request: setup_page.host_ok(request, hosts),
                       host_refusal=setup_page.bad_host_text).routes(),
            *Reader(tools, sm, lan_cidrs=lan_cidrs).routes()]


_FORBIDDEN_PROOF_KEYS = frozenset({
    "jwks_override", "ca_pem", "client_secret", "bind_pw", "opener", "before_bind", "enterprise_session",
    "cookie_nonce",
})


def _sanitize_proof(raw: dict) -> dict:
    """Drop internal override and underscore-prefixed keys from client-supplied factor proofs."""
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and not k.startswith("_") and k not in _FORBIDDEN_PROOF_KEYS
    }


async def _refuse_web_token(request: Request) -> JSONResponse | None:
    """Refuse a paired web-unit Bearer token on routes reserved for direct API or user callers."""
    header = request.headers.get("authorization", "")
    scheme, _, tok = header.partition(" ")
    raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else None
    if raw_tok:
        got = await run_in_threadpool(pairing.authorize, raw_tok, request.headers.get("x-spoolwarden-client"))
        if got is not None and got[1] == "web":
            return _err(403, "forbidden", "the web unit's token is for the web unit's routes only")
    return None


def create_app(sm: Spoolman | None = None, claude=None, printers=None, camera_hub=None,
               mapper: mapping.Mapper | None = None, enabled_modules: frozenset[str] | None = None,
               setup: dict | None = None) -> Starlette:
    """The phone app's API, plus the setup page (/setup, setup_page.py; `setup` = its test hooks)."""
    cfg = config.load()
    storage.migrate_at_start()                  # the first start of this version writes storage.xml (the Hub unit)
    on = enabled_modules if enabled_modules is not None else modules.enabled(cfg)
    sm = sm if sm is not None else Spoolman(cfg["spoolman_url"])
    if "printers" in on:
        printers = printers if printers is not None else Manager(spoolman=sm)  # started by __main__, not here
        # stopped by __main__'s lifespan; the Manager's `cert_changed` also refuses the camera
        camera_hub = camera_hub if camera_hub is not None else camera.Hub(printer_state=printers.state)
        mapper = mapper if mapper is not None else mapping.Mapper(printers)
    # else: the gated routes never reach these; nothing printer-related is built
    station: list = [None, None]  # [url, client]: the client (and its back-off) lives as long as the url does
    cap = ReadCap(config.paths().state / "reads.json", cfg["reads_per_day"])

    def station_client() -> StationClient | None:  # sync: one client (and back-off) per station url
        url = (config.load().get("station") or {}).get("url")
        if not url:
            return None
        if station[0] != url:
            station[:] = [url, StationClient(url)]
        return station[1]

    def rules() -> dict:  # sync: call it from inside the threadpool
        return storage.current()

    def info_body(request: Request | None = None) -> dict:
        c = config.load()
        client = _client_ctx(request, client_type="api", surface="api") if request is not None and "enterprise" in on else None
        return {"name": c["server_name"], "version": __version__, "api": API_VERSION,
                "apk_version": _apk_version(), "modules": sorted(on),
                "look": config.look(c),
                "hub_id": pairing.hub_id(),
                "enterprise": _enterprise_info(c, on, client)}

    @_handle
    async def info(request: Request):
        return JSONResponse(await run_in_threadpool(info_body, request))

    def _client_ctx(request: Request, *, client_type: str = "api", surface: str = "api"):
        from . import enterprise
        from .enterprise.auth.types import ClientContext
        from .setup_page import SetupPage
        # the web unit's administrator sign-in for a connector carries the approving browser's address as one more
        # vouched-for hop (`_web_unit_hop_address`; "" when the walk finds none, which every allow-list refuses)
        hop = _web_unit_hop_address(request, client_type=client_type)
        client_ip = hop if hop is not None else SetupPage._effective_client_ip(request)
        device_marker = enterprise.users.clean_device_marker(request.headers.get(enterprise.users.DEVICE_HEADER))
        net = enterprise.users.client_network(client_ip) if client_ip else ""
        return ClientContext(
            kind="client",
            surface=surface,
            client_type=client_type or "api",
            client_ip=client_ip,
            user_agent=request.headers.get("user-agent", ""),
            network=net,
            device_marker=device_marker,
            origin=request.headers.get("origin", ""),
        )

    def _serialize_provider(prov, *, enrolled: bool | None = None) -> dict:
        # `enrolled` is a session-only field: only a signed-in caller's own list carries it
        ui = prov.ui
        out = {
            "id": prov.id,
            "kind": prov.kind.value if hasattr(prov.kind, "value") else str(prov.kind),
            "roles": sorted(prov.roles),
            "phishing_resistant": bool(prov.phishing_resistant),
            "ui": {
                "label_key": ui.label_key,
                "prompt_key": ui.prompt_key,
                "input_kind": ui.input_kind,
                "fields": list(ui.fields),
            },
        }
        if enrolled is not None:
            out["enrolled"] = bool(enrolled)
        return out

    def _serialize_credential(cred) -> dict:
        return {
            "id": cred.id,
            "user_id": cred.user_id,
            "type": cred.type,
            "state": cred.state,
            "name": cred.name,
            "created_at": cred.created_at.isoformat() if isinstance(cred.created_at, datetime) else cred.created_at,
            "changed_at": cred.changed_at.isoformat() if isinstance(cred.changed_at, datetime) else cred.changed_at,
            "last_used_at": cred.last_used_at.isoformat() if isinstance(cred.last_used_at, datetime) else cred.last_used_at,
            "expires_at": cred.expires_at.isoformat() if isinstance(cred.expires_at, datetime) else cred.expires_at,
        }

    def _format_api_outcome(outcome, *, client_type: str = "api", exchange_shape: bool = False, legacy_mfa: bool = False) -> JSONResponse:
        from . import enterprise
        state = outcome.state
        if state == "REFUSED":
            status = int(outcome.http_status or 401)
            code = outcome.error_code or (
                "ent_db_unavailable" if status == 503 else
                "rate_limited" if status == 429 else
                "invalid_code" if exchange_shape else
                "invalid_mfa_code" if legacy_mfa else
                "invalid_credentials"
            )
            if legacy_mfa:
                # the legacy MFA route keeps its own answers: a wrong code, a spent or unknown challenge, and an
                # account that no longer holds the factor (its MFA was reset meanwhile) is 401 mfa_not_enabled
                code = _LEGACY_MFA_CODES.get(code, code)
                if code == "factor_not_applicable":
                    status, code = 401, "mfa_not_enabled"
            if status == 503 or code == "ent_db_unavailable":
                return _err(503, "ent_db_unavailable", _db_unavailable_message(), code="ent_db_unavailable")
            if code == "admins_local_only":
                return _err(403, "admins_local_only", _admins_local_only_message(), code="admins_local_only")
            if code == "admin_ip_denied" and status == 403:
                return _err(403, "admin_ip_denied", "admin IP not allowed", code="admin_ip_denied")
            if status == 429:
                retry_after = max(1, int(outcome.retry_after_s or 1))
                resp = JSONResponse(
                    {"error": code, "code": code, "message": "rate limit exceeded", "retry_after": retry_after},
                    status_code=429,
                    headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
                )
                return resp
            default_msg = (
                "invalid or expired authorization code" if exchange_shape else
                "invalid or expired MFA challenge" if legacy_mfa and code == "invalid_mfa_token" else
                "invalid MFA code" if legacy_mfa else
                "Invalid username or password"
            )
            resp = _err(status, code, default_msg, code=code)
            if outcome.retry_after_s > 0:
                resp.headers["Retry-After"] = str(max(1, int(outcome.retry_after_s)))
            resp.headers["Cache-Control"] = "no-store"
            return resp
        if state == "CHALLENGE":
            ch = outcome.challenge
            ch_dict = (
                {
                    "provider_id": ch.provider_id,
                    "input_kind": ch.input_kind,
                    "data": dict(ch.data),
                    "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
                }
                if ch is not None else None
            )
            return JSONResponse(
                {
                    "state": "CHALLENGE",
                    "pending_ref": outcome.pending_ref,
                    "challenge": ch_dict,
                    "options": list(outcome.options),
                },
                headers={"Cache-Control": "no-store"},
            )
        if state == "NEED":
            return JSONResponse(
                {
                    "state": "NEED",
                    "mfa_required": True,
                    "mfa_token": outcome.pending_ref,
                    "pending_ref": outcome.pending_ref,
                    "options": list(outcome.options),
                },
                headers={"Cache-Control": "no-store"},
            )
        sess = outcome.session or {}
        prin = outcome.principal
        user_id = prin.id if prin is not None else str(sess.get("user_id") or "")
        username = prin.username if prin is not None else str(sess.get("username") or "")
        role_id = prin.role_id if prin is not None else str(sess.get("role") or "")
        perms = (
            prin.permissions
            if prin is not None and prin.permissions
            else (enterprise.rbac.effective_permissions(role_id) if role_id else {})
        )
        restrictions = tuple(outcome.restrictions or (prin.restrictions if prin is not None else ()) or sess.get("restrictions") or ())
        must_change = ("change_password" in restrictions) or bool(sess.get("must_change_password"))
        mfa_enroll = ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required"))
        if exchange_shape:
            out: dict = {
                "token": outcome.session_token,
                "user": {"id": user_id, "username": username},
                "role": role_id,
                "permissions": [k for k, lvl in perms.items() if lvl > 0],
                "must_change_password": must_change,
            }
            if mfa_enroll:
                out["mfa_enroll_required"] = True
            return JSONResponse(out, headers={"Cache-Control": "no-store"})
        out = {
            "token": outcome.session_token,
            "user": {"id": user_id, "username": username},
            "role": role_id,
            "permissions": [k for k, lvl in perms.items() if lvl > 0],
            "client": client_type or str(sess.get("client_type") or "api"),
        }
        if mfa_enroll:
            out["mfa_enroll_required"] = True
        if must_change:
            out["must_change_password"] = True
        if "enrol_phr" in restrictions:
            out["phr_enroll_required"] = True
        if restrictions:
            out["restrictions"] = list(restrictions)
        if outcome.device_marker:
            out["device_marker"] = outcome.device_marker
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    def _map_factor_exception(exc: Exception) -> JSONResponse:
        mapped = _store_error_response(exc)
        if mapped is not None:
            return mapped
        if isinstance(exc, KeyError):
            return _err(400, "provider_unknown", f"unknown authentication provider: {exc}", code="provider_unknown")
        status = getattr(exc, "status", None)
        code = getattr(exc, "code", None)
        if status is not None or code is not None:
            return _err(int(status or 400), str(code or "bad_request"), str(exc) or str(code or "bad_request"), code=str(code or "bad_request"))
        if isinstance(exc, ValueError):
            return _err(400, "bad_request", str(exc), code="bad_request")
        raise exc

    async def _store_down() -> JSONResponse | None:
        """The store check of the anonymous sign-in routes (`signin.store_check`), made before they answer: 503
        `ent_db_unavailable` while the store is unreachable or a restore is pending (break-glass off), else None."""
        from .enterprise.auth import signin
        from .enterprise.store.errors import StoreUnavailable
        try:
            await run_in_threadpool(signin.store_check)
        except StoreUnavailable as exc:
            return _store_error_response(exc)
        return None

    @_handle
    async def auth_login(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        body = await _json(request)
        username = body.get("username")
        password = body.get("password")
        client = _opt(body, "client", str, "api")
        raw_provider = _opt(body, "provider", str, "")
        if not isinstance(username, str) or not username.strip():
            raise BadRequest("username is required", "username")
        if not isinstance(password, str) or not password:
            raise BadRequest("password is required", "password")
        if len(password) > 256:
            raise BadRequest("password is too long", "password")
        from . import enterprise
        if len(username) > enterprise.users.MAX_USERNAME_LEN:
            raise BadRequest("username is too long", "username")

        from .enterprise import login_gate
        from .enterprise.auth import signin
        ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type=client, surface="api"))

        def _run():
            # a compatibility form of the generic factor routes: the engine picks the provider unless one is named
            proof = {"username": username.strip(), "password": password}
            if raw_provider:
                pid = "password" if raw_provider == "local" else raw_provider
                return signin.begin(pid, proof, ctx)
            return signin.begin_identify(proof, ctx)

        try:
            place = await run_in_threadpool(lambda: signin.gate_place(ctx, username=username.strip()))
            outcome = await _in_account_gate(login_gate, place, _run)
        except login_gate.GateFull:
            return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome, client_type=client)

    @_handle
    async def auth_mfa_verify(request: Request):
        if (refused := await _refuse_web_token(request)) is not None:
            return refused
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        body = await _json(request)
        mfa_token = body.get("mfa_token") or body.get("pending_ref")
        code = body.get("code")
        recovery_code = body.get("recovery_code")
        if not isinstance(mfa_token, str) or not mfa_token.strip():
            raise BadRequest("mfa_token is required", "mfa_token")
        has_code = isinstance(code, str) and bool(code.strip())
        has_recovery = isinstance(recovery_code, str) and bool(recovery_code.strip())
        if not has_code and not has_recovery:
            raise BadRequest("code or recovery_code is required", "code")

        from .enterprise import login_gate
        from .enterprise.auth import signin
        ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type="api", surface="api"))

        def _run():
            provider_id, proof = signin.legacy_mfa_step(code if has_code else "", recovery_code if has_recovery else "")
            return signin.continue_step(mfa_token.strip(), provider_id, proof, ctx)

        try:
            place = await run_in_threadpool(lambda: signin.gate_place(ctx, pending_ref=mfa_token.strip()))
            outcome = await _in_account_gate(login_gate, place, _run)
        except login_gate.GateFull:
            return _gate_full(_err(401, "invalid_mfa_code", "invalid MFA code", code="invalid_mfa_code"))
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome, client_type="", legacy_mfa=True)   # the client the login named

    @_authed
    async def auth_mfa_enroll(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        user = getattr(request.state, "user", None)
        if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
            return _err(403, "forbidden", "enterprise user session required")
        if getattr(principal, "source", "local") != "local":
            # the legacy MFA routes' answer for a directory or SSO account, as they have always given it
            return _err(403, "mfa_handled_by_idp", "MFA for this account is handled by its identity provider")
        from . import http_body
        try:
            body = await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP, allow_empty=True)
        except http_body.BadBody as e:
            raise BadRequest(str(e)) from None
        current_code = _opt(body, "current_code", str, "")
        if len(current_code) > 64:
            raise BadRequest("current_code is too long", "current_code")
        enrol_code = _opt(body, "enrol_code", str, "")
        if len(enrol_code) > 64:
            raise BadRequest("enrol_code is too long", "enrol_code")

        def _run():
            from .enterprise.auth import signin
            ctx = _client_ctx(request, client_type="api", surface="api")
            req_data = {
                "enrol_code": enrol_code,
                "current_code": current_code,
                "enterprise_session": getattr(request.state, "token", "") or "",
            }
            return signin.enrol_begin(principal, "totp", req_data, ctx)

        from .enterprise.auth.helper_client import HelperRefused
        try:
            ch = await run_in_threadpool(_run)
        except HelperRefused as exc:
            # the helper's refusal of the enrolment code keeps the route's own answers (no `code` key in the body)
            if exc.status == 403 and exc.code in ("enrol_code_required", "invalid_enrol_code"):
                return _err(403, exc.code, exc.error)
            return _map_factor_exception(exc)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        data = dict(ch.data or {})
        out: dict = {"ok": True, **data}
        if ch.credential_id:
            out["credential_id"] = ch.credential_id
        if data.get("uri") and not data.get("qr_svg"):
            from .enterprise import mfa as ent_mfa
            out["qr_svg"] = ent_mfa.qr_svg(data["uri"])
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @_authed
    async def auth_mfa_confirm(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        user = getattr(request.state, "user", None)
        if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
            return _err(403, "forbidden", "enterprise user session required")
        if getattr(principal, "source", "local") != "local":
            # the legacy MFA routes' answer for a directory or SSO account, as they have always given it
            return _err(403, "mfa_handled_by_idp", "MFA for this account is handled by its identity provider")
        body = await _json(request)
        if body.get("secret") is not None:
            raise BadRequest("secret must not be supplied by client", "secret")
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            raise BadRequest("code is required", "code")
        if len(code.strip()) > 32:
            raise BadRequest("code is too long", "code")
        cred_id = _opt(body, "credential_id", str, "")

        def _run():
            from .enterprise.auth import signin
            ctx = _client_ctx(request, client_type="api", surface="api")
            proof = {
                "code": code.strip(),
                "enterprise_session": getattr(request.state, "token", "") or "",
                "session_id": user.get("session_id") or "",
            }
            if cred_id:
                proof["credential_id"] = cred_id
            return signin.enrol_finish(principal, "totp", proof, ctx)

        from .enterprise.auth.helper_client import HelperRefused
        try:
            await run_in_threadpool(_run)
        except HelperRefused as exc:
            # the helper answers a wrong code `invalid_mfa_code`; a pending enrolment gone after its failures (no
            # code) reads the same
            if exc.status == 400 and not exc.code:
                return _err(400, "invalid_mfa_code", "invalid TOTP verification code", code="invalid_mfa_code")
            return _map_factor_exception(exc)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        # the legacy route's reply is unchanged; the generic enrol/confirm route answers the credential
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @_authed
    async def auth_change_password(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        user = getattr(request.state, "user", None)
        if principal is None or getattr(principal, "type", None) != "user" or user is None or not user.get("session_id"):
            return _err(403, "forbidden", "enterprise user session required")
        body = await _json(request)
        current_pw = body.get("current_password")
        new_pw = body.get("new_password")
        if not isinstance(current_pw, str) or not current_pw:
            raise BadRequest("current_password is required", "current_password")
        if not isinstance(new_pw, str) or not new_pw:
            raise BadRequest("new_password is required", "new_password")
        if len(current_pw) > 256 or len(new_pw) > 256:
            raise BadRequest("password is too long", "new_password")

        def _run():
            from .enterprise.auth import helper_client
            from .setup_page import SetupPage
            client_ip = SetupPage._effective_client_ip(request)
            raw_tok = getattr(request.state, "token", "") or ""
            return helper_client.call(
                "enterprise_change_password",
                {
                    "user_id": principal.id,
                    "current_password": current_pw,
                    "new_password": new_pw,
                    "keep_session_id": principal.session_id,
                },
                client=client_ip,
                enterprise_session=raw_tok,
            )

        try:
            await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @_handle
    async def auth_exchange(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        body = await _json(request)
        code = body.get("code")
        verifier = body.get("code_verifier")
        redirect_uri = body.get("redirect_uri")
        if not isinstance(code, str) or not code.strip():
            raise BadRequest("code is required", "code")
        if not isinstance(verifier, str) or not verifier.strip():
            raise BadRequest("code_verifier is required", "code_verifier")
        # every code is minted for a redirect: the exchange names it (RFC 6749 4.1.3)
        if not isinstance(redirect_uri, str) or not redirect_uri.strip():
            raise BadRequest("redirect_uri is required", "redirect_uri")

        def _run():
            from .enterprise.auth import signin
            ctx = _client_ctx(request, client_type="client", surface="pkce")
            return signin.exchange_pkce(code.strip(), verifier.strip(), redirect_uri.strip(), ctx)

        try:
            outcome = await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome, exchange_shape=True)

    # ---------- generic factor routes (Invariant 9) ----------
    # anonymous: the policy's first factors only (the `/api/info` methods), whatever role or name is asked for;
    # a valid user session, restricted ones included, gets its own account's list in role first, second or all
    @_handle
    async def auth_factors_available(request: Request):
        if (refused := await _refuse_web_token(request)) is not None:
            return refused
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        header = request.headers.get("authorization", "")
        scheme, _, tok = header.partition(" ")
        raw_tok = tok.strip() if scheme.lower() == "bearer" and tok.strip() else ""

        def _run():
            from .enterprise.auth import signin
            principal = None
            if raw_tok:
                _user, found, _code = _verify_enterprise_token(raw_tok)
                if found is not None and getattr(found, "type", None) == "user":
                    principal = found
            role_filter = None
            if principal is not None:
                role_filter = request.query_params.get("role") or None
                if role_filter == "all":
                    role_filter = None
                if role_filter not in (None, "first", "second"):
                    raise BadRequest("role must be first, second or all", "role")
            ctx = _client_ctx(request, client_type="api", surface="api")
            pairs = signin.available_factors(principal, ctx, role=role_filter)
            return {"providers": [_serialize_provider(p, enrolled=e) for p, e in pairs]}

        try:
            body = await run_in_threadpool(_run)
        except BadRequest:
            raise
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @_handle
    async def auth_factor_begin(request: Request):
        if (refused := await _refuse_web_token(request)) is not None:
            return refused
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        body = await _json(request)
        provider_id = body.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")
        client = _opt(body, "client", str, "api")
        pkce_challenge = _opt(body, "pkce_challenge", str, "")
        redirect_uri = _opt(body, "redirect_uri", str, "")
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k not in ("provider", "client", "pkce_challenge", "redirect_uri")
        }
        proof_or_init = _sanitize_proof(raw_proof)

        from .enterprise import login_gate
        from .enterprise.auth import registry, signin

        def _run():
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            return signin.begin(
                provider_id.strip(),
                proof_or_init,
                ctx,
                pkce_challenge=pkce_challenge,
                redirect_uri=redirect_uri,
            )

        try:
            ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type=client, surface="api"))
            # a proof that names an account waits in that account's gate, as /api/auth/login does
            typed = str(proof_or_init.get("username") or "").strip() if isinstance(proof_or_init, dict) else ""
            place = await run_in_threadpool(lambda: signin.gate_place(ctx, username=typed)) if typed else signin.GatePlace()
            outcome = await _in_account_gate(login_gate, place, _run)
        except login_gate.GateFull:
            return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome, client_type=client)

    @_handle
    async def auth_factor_verify(request: Request):
        if (refused := await _refuse_web_token(request)) is not None:
            return refused
        if "enterprise" not in on:
            return _module_off("enterprise")
        if (down := await _store_down()) is not None:
            return down
        body = await _json(request)
        pending_ref = body.get("pending_ref") or body.get("mfa_token")
        provider_id = body.get("provider")
        if not isinstance(pending_ref, str) or not pending_ref.strip():
            raise BadRequest("pending_ref is required", "pending_ref")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k not in ("pending_ref", "mfa_token", "provider")
        }
        proof = _sanitize_proof(raw_proof)

        from .enterprise import login_gate
        from .enterprise.auth import registry, signin

        def _run():
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            return signin.continue_step(pending_ref.strip(), provider_id.strip(), proof, ctx)

        def _redirect_federated() -> bool:
            from .enterprise.auth.types import Kind
            registry.ensure_builtins_loaded()
            try:
                prov = registry.get(provider_id.strip())
            except KeyError:
                return False
            return prov.kind == Kind.FEDERATED and prov.ui.input_kind == "redirect"

        try:
            ctx = await run_in_threadpool(lambda: _client_ctx(request, client_type="api", surface="api"))
            # a redirect sign-in (SAML, OIDC) completes only on its own return route, bound to the browser's cookie:
            # a reference and a provider's answer sent here complete nothing
            if await run_in_threadpool(_redirect_federated):
                try:
                    event_sink.emit(
                        "auth.login_failed",
                        {"type": "hub", "id": provider_id.strip()},
                        {"username": "", "method": provider_id.strip(), "ip": ctx.client_ip,
                         "reason": "factor_not_applicable"},
                    )
                except Exception:  # noqa: BLE001
                    pass
                return _err(400, "factor_not_applicable", "this sign-in completes on the provider's return page",
                            code="factor_not_applicable")
            # a first factor on a sign-in begun without a name waits in the gate of the account its proof names
            typed = str(proof.get("username") or "").strip() if isinstance(proof, dict) else ""
            place = await run_in_threadpool(
                lambda: signin.gate_place(ctx, username=typed, pending_ref=pending_ref.strip())
            )
            outcome = await _in_account_gate(login_gate, place, _run)
        except login_gate.GateFull:
            return _gate_full(_err(401, "invalid_credentials", "Invalid username or password", code="invalid_credentials"))
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome)

    @_authed
    async def auth_factors_list(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")

        def _run():
            from . import enterprise
            from .enterprise.auth import registry
            registry.ensure_builtins_loaded()
            pol = enterprise.policy.load_policy()
            ctx = _client_ctx(request, client_type="api", surface="api")
            provs = registry.available(None, pol, ctx)
            tok = getattr(request.state, "token", "") or ""
            creds = enterprise.users.list_credentials(principal.id, session_token=tok)
            return {
                "credentials": [_serialize_credential(c) if not isinstance(c, dict) else c for c in creds],
                "providers": [_serialize_provider(p) for p in provs],
            }

        return JSONResponse(await run_in_threadpool(_run), headers={"Cache-Control": "no-store"})

    @_authed
    async def auth_factor_enrol_begin(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")
        body = await _json(request)
        provider_id = body.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")
        req_data = _sanitize_proof({k: v for k, v in body.items() if k != "provider"})
        req_data["enterprise_session"] = getattr(request.state, "token", "") or ""

        def _run():
            from .enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            ctx = _client_ctx(request, client_type="api", surface="api")
            return signin.enrol_begin(principal, provider_id.strip(), req_data, ctx)

        try:
            ch = await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse(
            {
                "ok": True,
                "provider": ch.provider_id,
                "credential_id": ch.credential_id,
                "data": dict(ch.data or {}),
                "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
            },
            headers={"Cache-Control": "no-store"},
        )

    @_authed
    async def auth_factor_enrol_confirm(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")
        body = await _json(request)
        provider_id = body.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")
        raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "provider"
        }
        proof = _sanitize_proof(raw_proof)
        proof["enterprise_session"] = getattr(request.state, "token", "") or ""
        proof["session_id"] = principal.session_id or ""

        def _run():
            from .enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            ctx = _client_ctx(request, client_type="api", surface="api")
            return signin.enrol_finish(principal, provider_id.strip(), proof, ctx)

        try:
            cred = await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse({"ok": True, "credential": _serialize_credential(cred)}, headers={"Cache-Control": "no-store"})

    @_authed
    async def auth_factor_revoke(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")
        cred_id = (request.path_params.get("credential_id") or "").strip()
        if not cred_id:
            raise BadRequest("credential_id is required", "credential_id")
        from . import http_body
        try:
            body = await http_body.read_json_object(request, http_body.DEFAULT_JSON_CAP, allow_empty=True)
        except http_body.BadBody as e:
            raise BadRequest(str(e)) from None
        target_user_id = _opt(body, "user_id", str, "") or principal.id
        proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "user_id"
        }
        proof = {**_sanitize_proof(proof), "enterprise_session": getattr(request.state, "token", "") or ""}

        def _run():
            from .enterprise.auth import signin
            ctx = _client_ctx(request, client_type="api", surface="api")
            signin.revoke_credential(principal, target_user_id, cred_id, proof, ctx)

        try:
            await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse({"ok": True, "revoked": True}, headers={"Cache-Control": "no-store"})

    @_authed
    async def auth_step_up_begin(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")
        body = await _json(request)
        provider_id = body.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")

        def _run():
            from .enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            ctx = _client_ctx(request, client_type="api", surface="api")
            return signin.step_up_begin(principal, provider_id.strip(), ctx)

        try:
            ch = await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return JSONResponse(
            {
                "ok": True,
                "challenge": {
                    "provider_id": ch.provider_id,
                    "input_kind": ch.input_kind,
                    "data": dict(ch.data or {}),
                    "expires_at": ch.expires_at.isoformat() if isinstance(ch.expires_at, datetime) else ch.expires_at,
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    @_authed
    async def auth_step_up_verify(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "type", None) != "user":
            return _err(403, "forbidden", "enterprise user session required")
        body = await _json(request)
        provider_id = body.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise BadRequest("provider is required", "provider")
        proof = body.get("proof") if isinstance(body.get("proof"), dict) else {
            k: v for k, v in body.items() if k != "provider"
        }
        proof = {**_sanitize_proof(proof), "enterprise_session": getattr(request.state, "token", "") or ""}

        def _run():
            from .enterprise.auth import registry, signin
            registry.ensure_builtins_loaded()
            registry.get(provider_id.strip())
            ctx = _client_ctx(request, client_type="api", surface="api")
            return signin.step_up_verify(principal, provider_id.strip(), proof, ctx)

        try:
            outcome = await run_in_threadpool(_run)
        except Exception as exc:  # noqa: BLE001
            return _map_factor_exception(exc)
        return _format_api_outcome(outcome)

    @_authed
    async def auth_logout(request: Request):
        if "enterprise" not in on:
            return _module_off("enterprise")
        user = getattr(request.state, "user", None)
        if user and user.get("session_id"):
            from . import enterprise
            await run_in_threadpool(enterprise.sessions.revoke_session, user["session_id"])
            try:
                event_sink.emit(
                    "auth.logout",
                    {"type": "hub", "id": user.get("username") or ""},
                    {"surface": "api"},
                    actor={"type": "user", "id": user["id"], "name": user.get("username") or ""},
                )
            except Exception:
                pass
        return JSONResponse({"logged_out": True})

    @_authed
    async def auth_approver(request: Request):
        """For the web unit only (WEB_ONLY_PATHS; not the kit's own phone web app): whether the account that approved
        an MCP connector grant is still an active enterprise administrator (F-069). The web unit asks it before it
        honours such a grant (`recheck`); at the approval itself it sends the approval sign-in's session `token`,
        whose assurance the root helper reads itself and holds to the floor of an admin-class function write
        (`admin_min_aal`), and an approval that passes is answered with the helper's `approval` stamp for the grant to
        keep. A re-check sends that stamp back: the helper answers it only for an approval this account made. An
        assurance level sent with the request is never taken: such a request is refused."""
        device = getattr(request.state, "device", None)
        if not device or await run_in_threadpool(_device_kind, device, "web") != "web":
            return _err(403, "forbidden", "this route is for the web unit only")
        body = await _json(request)
        uid = body.get("user_id")
        approved_at = body.get("approved_at", 0)
        token, recheck = body.get("token"), body.get("recheck") is True
        approval = body.get("approval")
        if "aal" in body or "auth_method" in body:
            return JSONResponse({"approver": False})
        if not recheck and not (isinstance(token, str) and token and len(token) <= 512):
            return JSONResponse({"approver": False})
        if recheck and not (isinstance(approval, str) and approval and len(approval) <= 128):
            return JSONResponse({"approver": False})
        if ("enterprise" not in on or not isinstance(uid, str) or not uid or len(uid) > 64
                or isinstance(approved_at, bool) or not isinstance(approved_at, (int, float))
                or not math.isfinite(approved_at)):
            return JSONResponse({"approver": False})
        ask: dict = ({"user_id": uid, "approved_at": approved_at, "recheck": True, "approval": approval} if recheck
                     else {"user_id": uid, "approved_at": approved_at, "token": token})
        from . import enterprise
        from .enterprise.auth import helper_client

        def _check() -> dict:
            # the account row is the helper's to read here (no session of that account): one boolean from it, and
            # at an approval the helper's stamp for the grant
            try:
                reply = helper_client.call("enterprise_approver_check", ask)
            except helper_client.HelperRefused as exc:
                if exc.status == 503:
                    raise
                return {"approver": False}
            if reply.get("approver") is not True:
                return {"approver": False}
            # the Hub revoked this account's sessions after the approval (E14): the grant ends with them
            if enterprise.sessions.sessions_revoked_at(uid) > float(approved_at):
                return {"approver": False}
            stamp = reply.get("approval")
            return {"approver": True, **({"approval": stamp} if not recheck and isinstance(stamp, str) else {})}
        try:
            answer = await run_in_threadpool(_check)
        except Exception as exc:  # noqa: BLE001 - DB outage returns 503; other errors approve nothing
            mapped = _store_error_response(exc)
            if mapped is not None:
                return mapped
            answer = {"approver": False}
        return JSONResponse(answer)

    @_authed
    async def auth_me(request: Request):
        user = getattr(request.state, "user", None)
        if user is not None:
            return JSONResponse({
                "user": {"id": user["id"], "username": user["username"]},
                "role": user.get("role"),
                "permissions": list(user.get("permissions") or ()),
            })
        dev_id = getattr(request.state, "device", None)
        role = await run_in_threadpool(pairing.role_of, dev_id) if dev_id else None
        return JSONResponse({"device": dev_id, "role": role, "permissions": []})

    @_handle
    async def pair(request: Request):
        code = (await _json(request)).get("code")
        try:
            token = await run_in_threadpool(pairing.redeem_code, code)
        except pairing.CodeSpent as e:
            return _err(401, "code_expired", str(e))
        except pairing.PairingError as e:
            return _err(401, "unauthorized", str(e))
        dev_id = await run_in_threadpool(pairing.check, token)
        role = await run_in_threadpool(pairing.role_of, dev_id) if dev_id else None
        return JSONResponse({"token": token, "role": role})

    @_authed
    async def unpair(request: Request):
        """A client leaving: only the calling token is revoked. Clients call it best effort when they forget the server."""
        device = request.state.device
        revoked = await run_in_threadpool(pairing.revoke, device)
        log.info("unpair device_id=%s result=%s", device, "ok" if revoked else "already-gone")
        return JSONResponse({"revoked": True})

    def _charge(device):
        """The daily cap, taken only when a read goes to the cloud (a local read is free); the refund gives it back."""
        def take():
            ticket = cap.take(device)
            return lambda: intake.refund_quietly(cap, ticket, device)
        return take

    def _refund_on_outage(fn):
        try:
            return fn()
        except ReadError as e:
            if e.refund is not None and e.code in ("unreachable", "api_error"):
                e.refund()
            raise

    @_authed
    async def intake_read(request: Request):
        from . import http_body
        request._body = await http_body.read_bytes(request, intake.MAX_PHOTOS * intake.MAX_PHOTO_BYTES + 256 * 1024)
        async with request.form(max_files=intake.MAX_PHOTOS, max_fields=10) as form:
            photos = []
            for i, f in enumerate(form.getlist("photo")):
                if not isinstance(f, UploadFile):
                    raise BadRequest("photo must be a file upload")
                photos.append((f.filename or f"photo{i + 1}", await f.read(intake.MAX_PHOTO_BYTES + 1)))
            hint = form.get("hint") or ""
            tag = form.get("tag") or ""
        if not isinstance(hint, str) or not isinstance(tag, str):
            raise BadRequest("hint and tag must be text fields")
        images = intake.check_photos(photos)
        uid = tags.normalize_uid(tag) if tag.strip() else None
        device = request.state.device

        def run() -> dict:
            ctx = intake.read_context(config.load(), sm, station_client(), app_tag=uid is not None)
            return intake.read_labels(sm, images, hint[:MAX_HINT], uid, claude, **ctx, charge=_charge(device))
        return JSONResponse(await run_in_threadpool(_refund_on_outage, run))

    @_authed
    async def intake_retry(request: Request):
        read_id = request.path_params["read_id"]
        device = request.state.device

        def run() -> dict:
            if not intake.is_kept(read_id):  # an unknown or expired read fails with not_found, using no read
                return intake.retry(read_id, sm, claude)
            return intake.retry(read_id, sm, claude, charge=_charge(device), orders=intake.read_context(
                config.load(), sm, None, app_tag=True)["orders"])
        return JSONResponse(await run_in_threadpool(_refund_on_outage, run))

    # ---------- the web unit's label reads: the kit's cap and order history, never its files ----------
    @_authed
    async def cap_take(request: Request):
        """One read off the shared cap; the ticket gives it back (cap_refund) within intake.TICKET_TTL."""
        ticket = await run_in_threadpool(cap.take, request.state.device)
        return JSONResponse({"ok": True, "ticket": ticket})

    @_authed
    async def cap_refund(request: Request):
        """Give back the read of one live ticket this device's take returned (409 refund_refused otherwise)."""
        ticket = (await _json(request)).get("ticket")
        await run_in_threadpool(cap.refund, ticket, request.state.device)
        return JSONResponse({"ok": True})

    @_authed
    async def intake_orders(request: Request):
        """The order history for a label read's prompt (None: the orders module is off or no file is set). Only for
        the web unit's own device (role "web", set as root by `modules apply`): the kit's own reads use it in
        process, and no phone or PC needs the whole history."""
        if await run_in_threadpool(pairing.role_of, request.state.device) != pairing.WEB_ROLE:
            return _err(403, "forbidden", "the order history is for the web unit only")

        def build():
            cfg = config.load()
            path = (cfg.get("orders") or {}).get("file")
            return intake.load_orders(cfg) if path and Path(path).is_file() else None  # as read_context's
        return JSONResponse({"orders": await run_in_threadpool(build)})

    @_authed
    async def intake_share_corrections(request: Request):
        """What the phone and web apps show of Share corrections (design 04/05: the state only; it is switched on
        the Hub page or at the terminal): {saved, actual, differs, count, reason}, share_corrections.state."""
        from . import share_corrections
        return JSONResponse(await run_in_threadpool(lambda: share_corrections.state(config.load())))

    @_authed
    async def intake_add(request: Request):
        body = await _json(request)
        dry = _opt(body, "dry_run", bool, True)
        uid = _opt(body, "tag", str) or None
        read_id = _opt(body, "read_id", str) or None
        device = getattr(request.state, "device", None)

        def run():
            r = inventory.add_and_link(sm, body.get("items"), rules(), dry, uid)
            hid = None if r.dry else intake_history.record_save(r.saved, source="phone", device=_device_name(device),
                                                                read_id=read_id, tag=uid)
            return r, hid
        r, hid = await run_in_threadpool(run)
        return JSONResponse({"spool_ids": r.spool_ids, "lines": r.lines, "dry": r.dry, "items": r.items,
                             **({"history_id": hid} if hid else {})})

    # ---------- the intake history (intake_history.py) ----------
    def _hist(fn):
        @_authed
        async def route(request: Request):
            try:
                out = await fn(request)
            except intake_history.HistoryError as e:
                return _err(e.status, e.code, str(e))
            return out if isinstance(out, Response) else JSONResponse(out)
        return route

    def _ai_on() -> bool:
        return intake.reading_on(config.load())

    async def history_list(request: Request):
        return await run_in_threadpool(lambda: intake_history.list_records(_ai_on()))

    async def history_get(request: Request):
        return await run_in_threadpool(intake_history.get, request.path_params["hid"])

    async def history_photo(request: Request):
        thumb = request.query_params.get("size") == "thumb"
        fn = intake_history.photo_thumb if thumb else intake_history.photo
        data = await run_in_threadpool(fn, request.path_params["hid"], request.path_params["n"])
        return Response(data, media_type="image/jpeg", headers=intake_history.photo_headers(data, thumb=thumb))

    async def history_revise(request: Request):
        body = await _json(request)
        device = getattr(request.state, "device", None)

        def run() -> dict:          # a revision by Claude is a read: it counts against the daily cap
            return intake_history.revise(sm, request.path_params["hid"], body.get("note"), body.get("item"),
                                         client=claude, ai_on=_ai_on(), charge=_charge(device))
        if not _ai_on():
            raise intake_history.HistoryError(409, "ai_off", "label reading (ai_intake or local_intake) is off on "
                                                             "this server: edit the values by hand")
        return await run_in_threadpool(_refund_on_outage, run)

    async def history_apply(request: Request):
        body = await _json(request)
        device = _device_name(getattr(request.state, "device", None))
        return await run_in_threadpool(lambda: intake_history.apply(
            sm, request.path_params["hid"], proposal=_opt(body, "proposal", str), item=body.get("item"),
            values=body.get("values") if "proposal" not in body else None, spool_ids=body.get("spool_ids"),
            device=device))

    async def history_undo(request: Request):
        body = await _json(request)
        return await run_in_threadpool(intake_history.undo, sm, request.path_params["hid"], body.get("revision"))

    # ---------- the corrections waiting to be shared (reader_corrections.py): the list and Remove only; Send now,
    # the package and Remove all are on the Hub page ----------
    def _corr(fn):
        @_authed
        async def route(request: Request):
            try:
                return JSONResponse(await run_in_threadpool(fn, request))
            except reader_corrections.CorrectionsError as e:
                return _err(e.status, e.code, str(e), **e.extra)
        return route

    def corrections_list(request: Request):
        return reader_corrections.waiting(config.load())

    def corrections_remove(request: Request):
        return reader_corrections.remove(config.load(), request.path_params["cid"])

    # ---------- the intake station's button flow (station_flow.py) ----------
    def _flow(fn):
        async def route(request: Request):
            try:
                return JSONResponse(await fn(request))
            except station_flow.FlowError as e:
                return _err(e.status, e.code, str(e), display=e.display, **e.extra)
            except CapReached as e:
                return _err(429, "daily_cap", str(e), display=station_flow.lines("Read limit reached", "use phone"))
            except SpoolmanError as e:
                r = _to_response(e)
                return JSONResponse({**json.loads(r.body), "display": station_flow.lines("Spoolman down", "try again")},
                                    status_code=r.status_code)
        return _authed(route)

    async def station_tag(request: Request):
        return await run_in_threadpool(station_flow.tag_info, sm, request.path_params["uid"])

    async def station_recognize(request: Request):
        from . import http_body
        request._body = await http_body.read_bytes(request, intake.MAX_PHOTOS * intake.MAX_PHOTO_BYTES + 256 * 1024)
        async with request.form(max_files=intake.MAX_PHOTOS, max_fields=10) as form:
            files = form.getlist("image") or form.getlist("photo")
            photos = []
            for i, f in enumerate(files, 1):
                if not isinstance(f, UploadFile):
                    raise station_flow.FlowError(400, "bad_request", "image must be a file upload",
                                                 station_flow.lines("No photo", "try again"))
                photos.append((f.filename or f"station-{i}.jpg", await f.read(intake.MAX_PHOTO_BYTES + 1)))
        if not photos:
            raise station_flow.FlowError(400, "bad_request", "image must be a file upload",
                                         station_flow.lines("No photo", "try again"))
        try:
            images = intake.check_photos(photos)
        except PhotoError as e:
            raise station_flow.FlowError(400, "bad_photo", str(e), station_flow.lines("Bad photo", "try again")) from e
        return await run_in_threadpool(
            lambda: station_flow.recognize(sm, config.load(), images, claude, cap,
                                           getattr(request.state, "device", None)))

    @_authed
    async def station_hello(request: Request):
        """`spoolwarden station pair` calls this once: the first authenticated call claims the station's token. The
        station also tells the Hub about itself in the query: `fp` (the SHA-256 of its certificate),
        `port` and `version`, or `port`, `version` and `plain` (why it has no certificate). The Hub keeps them with the
        station's pairing; a call with none of them (an older station) stores nothing and is still answered."""
        q = request.query_params
        told = {k: q.get(k) for k in ("fp", "port", "version", "plain")}
        if told["plain"]:       # a reason is one clean line of bounded length before it is stored or shown
            told["plain"] = address_texts.clean_line(told["plain"]) or None
        if any(told.values()):
            kept = await run_in_threadpool(pairing.record_station_hello, request.state.device, told["fp"],
                                           told["port"], told["version"], told["plain"])
            if not kept:
                return _err(400, "bad_hello", "the certificate fingerprint, port or version is not valid, or this "
                                              "token is not a Weigh Station's")
        return JSONResponse({"ok": True, "voice": await run_in_threadpool(lambda: voice_tab.hello_voice(config.load()))})

    @_handle
    async def station_pair_request(request: Request):
        """An unpaired station asks to be paired (station_requests.py): no token yet, so no _authed."""
        body = await _json(request)
        try:
            out = await run_in_threadpool(station_requests.ask, body.get("request_id"), body.get("commit"),
                                          body.get("name"), request.client.host if request.client else "")
        except station_requests.RequestError as e:
            return _err(e.status, e.code, str(e))
        log.info("station pairing requested from %s", _safe(request.client.host if request.client else "?"))
        return JSONResponse(out, status_code=202)

    @_handle
    async def station_pair_reveal(request: Request):
        body = await _json(request)
        try:
            out = await run_in_threadpool(station_requests.reveal, request.path_params["request_id"], body.get("secret"))
        except station_requests.RequestError as e:
            return _err(e.status, e.code, str(e))
        return JSONResponse(out)

    @_handle
    async def station_pair_poll(request: Request):
        status, body = await run_in_threadpool(station_requests.poll, request.path_params["request_id"])
        return JSONResponse(body, status_code=status)

    async def station_save(request: Request):
        body = await _json(request)
        return await run_in_threadpool(lambda: station_flow.save(sm, rules(), body, returner=returner))

    async def station_return(request: Request):
        body = await _json(request)
        return await run_in_threadpool(lambda: station_flow.return_spool(sm, rules(), body, returner=returner))

    @_authed
    async def tag_lookup(request: Request):
        return JSONResponse({"spool": await run_in_threadpool(inventory.by_tag, sm, request.path_params["uid"])})

    @_authed
    async def spool_link(request: Request):
        body = await _json(request)
        tag = body.get("tag")
        if not isinstance(tag, str) or not tag.strip():
            raise BadRequest("tag is required")
        kw = dict(gross=_opt(body, "gross", float), location=_opt(body, "location", str),
                  force=_opt(body, "force", bool, False), dry=_opt(body, "dry_run", bool, True),
                  humidity=_opt(body, "humidity", float), remaining=_opt(body, "remaining", float))
        spool = await run_in_threadpool(
            lambda: inventory.open_spool(sm, request.path_params["id"], tag, rules(), **kw))
        out = {"spool": spool}
        if not kw["dry"] and isinstance(spool, dict) and spool.get("event_id") is not None:
            out["event_id"] = spool["event_id"]
        return JSONResponse(out)

    @_authed
    async def spool_update(request: Request):
        body = await _json(request)
        out = await run_in_threadpool(functools.partial(
            inventory.edit_spool, sm, request.path_params["id"], gross=_opt(body, "gross", float),
            remaining=_opt(body, "remaining", float), location=_opt(body, "location", str),
            empty=_opt(body, "empty", bool, False), dry=_opt(body, "dry_run", bool, True), rules=rules(),
            home=_opt(body, "home", str), auto_location=_opt(body, "auto_location", bool, False)))
        return JSONResponse(out)       # `spool` as before; `view`, `before` and `dry` are added; `home`: 409 not_checked_out

    def returner(spool_id: int, *, grams: float | None = None, dry: bool = False, gross: float | None = None) -> dict:
        """`inventory.return_spool`, or the Klipper family's when the spool sits in one of its printers' slots (the
        printer is then told to clear the slot when it answers). Sync: call it from inside the threadpool."""
        spool = sm.get(f"spool/{spool_id}")
        where = inventory.view_context().slot_of(spool.get("location")) or {}
        p = registry.load().get(where.get("printer_id") or "")
        kf = getattr(printers, "klipper", None) if p is not None and p.family == "klipper" else None
        if kf is not None:
            return kf.return_spool(sm, p.serial, spool_id, grams=grams, rules=rules(), dry=dry, gross=gross)
        out = inventory.return_spool(sm, spool_id, grams=grams, rules=rules(), dry=dry, gross=gross)
        if p is not None and p.family == "klipper":     # its family is not running: the Hub's record is all that changed
            log.warning("return: spool %s was in a slot of Klipper printer %s, which cannot be told (the Klipper family is "
                        "not running); only the Hub's record changed", spool_id, p.serial)
            out["printer_notified"] = False
        return out

    @_authed
    async def spool_return(request: Request):
        """`POST api/spools/{id}/return`: a checked-out spool goes back to its home (the place the rules chose when
        none was recorded) with no question and no body. `location` is where it went (None when the rules place it nowhere);
        `event_id` is its Undo. 409 not_checked_out otherwise."""
        sid = request.path_params["id"]
        if not sid.isdecimal():
            return _err(404, "not_found", f"no spool {sid}")
        out = await run_in_threadpool(returner, int(sid))
        return JSONResponse({**out, "location": out["view"]["location"] or None})

    @_authed
    async def spool_get(request: Request):
        spool = await run_in_threadpool(sm.get, f"spool/{request.path_params['id']}")
        return JSONResponse({"spool": spool, "view": inventory.spool_view(spool)})   # raw and phone shape, as PATCH gives

    def _caller_host(request: Request) -> str | None:
        raw = (request.headers.get("host") or "").split(",")[0].strip()
        host = raw.rsplit(":", 1)[0] if ":" in raw and not raw.endswith("]") else raw
        return host or None

    @_authed
    async def spool_search(request: Request):
        q = request.query_params.get("q", "")
        sealed = request.query_params.get("sealed", "").lower() in ("1", "true", "yes")
        flt = request.query_params.get("filter", "")
        offset, limit = inventory.page_args(request.query_params)
        host = _caller_host(request)

        def build() -> tuple[list[dict], str | None]:
            try:                    # `filter`: sealed, opened, loaded, low or checked_out; the rows carry their `view`
                rows = inventory.listing(sm, q, sealed, flt)
            except inventory.FilterError as e:
                raise BadRequest(str(e), "filter") from None
            return rows, hub_view.spoolman_url(config.load(), host)
        rows, sm_url = await run_in_threadpool(build)
        rows, paging = inventory.page(rows, offset, limit)
        return JSONResponse({"spools": rows, **paging, "filters": inventory.filter_names(),
                             **({"spoolman_url": sm_url} if sm_url else {})})

    @_authed
    async def filament_list(request: Request):
        q = request.query_params.get("q", "")
        offset, limit = inventory.page_args(request.query_params)
        rows = await run_in_threadpool(inventory.filaments, sm, q)
        rows, paging = inventory.page(rows, offset, limit)
        return JSONResponse({"filaments": rows, **paging})

    @_authed
    async def vendor_list(request: Request):
        return JSONResponse({"vendors": await run_in_threadpool(inventory.vendors, sm)})

    @_authed
    async def locations(request: Request):
        """Today's answer, a list of names (released apps read it): every storage location's name in fill order, then
        any other text a spool is stored at. A containers location is one name here; its containers are the spools'."""
        def names() -> list[str]:
            return inventory.known_locations(sm, [x.name for x in storage.current().locations])
        return JSONResponse({"locations": await run_in_threadpool(names)})

    @_authed
    async def storage_list(request: Request):
        """The storage locations with how full each is, the order a new spool goes by material, and notices
        (storage_api.view; the web app's twin and `spoolwarden locations --json` give the same data)."""
        return JSONResponse(await run_in_threadpool(storage_api.current_view, sm, storage.current()))

    def _number(q, name: str, kind=int):
        raw = q.get(name)
        if raw in (None, ""):
            return None
        try:
            return kind(raw)
        except ValueError:
            raise BadRequest(f"{name} must be a number", name) from None

    @_authed
    async def events_get(request: Request):
        """The Hub's events (alerts_api.events_answer): `since` (an id) or `since_at` (a time, UTC),
        `wait` up to 55 s, `kinds` (prefixes, comma separated), `limit`, `alert=1` (only what an alert type that is
        on covers) and `client` (the Hub page's browser id, for its test alert)."""
        q = request.query_params
        since, since_at = _number(q, "since"), q.get("since_at") or None
        if since is not None and since_at:
            raise BadRequest("give since or since_at, not both")
        if since is not None and since < 0:
            raise BadRequest("since must be 0 or more", "since")
        newest = _number(q, "newest")
        if newest is not None and (newest < 1 or newest > 1000):
            raise BadRequest("newest must be between 1 and 1000", "newest")
        wait_val = _number(q, "wait", float) or 0
        if newest is not None and (since is not None or since_at or wait_val > 0):
            raise BadRequest("give newest without since, since_at or wait")
        if since_at:
            try:
                since_at = alerts_api.parse_time(since_at)
            except ValueError as e:
                raise BadRequest(str(e), "since_at") from None
        client = (q.get("client") or "").strip()[:80]
        callers = [f"device:{request.state.device}"] + ([f"client:{client}"] if client else [])
        activity = q.get("activity", "").lower() in ("1", "true", "yes")
        subject = (q.get("subject") or "").strip() or None
        actor = (q.get("actor") or "").strip() or None
        decision = audit_read.decide(getattr(request.state, "user", None), module_on="enterprise" in on,
                                     caller=await run_in_threadpool(_feed_caller, request))
        out = await run_in_threadpool(functools.partial(       # the store shows security events only with it
            alerts_api.events_answer, since=since, since_at=since_at, wait=_number(q, "wait", float) or 0,
            kinds=q.get("kinds") or None, limit=_number(q, "limit") or events.LIMIT_DEFAULT,
            alert=q.get("alert", "").lower() in ("1", "true", "yes"), callers=callers,
            activity=activity, subject=subject, actor=actor, audit=decision,
            **({"newest": newest} if newest is not None else {})))
        if not decision.allowed:
            audit_read.strip(out)
        return JSONResponse(out)

    @_authed
    async def events_web(request: Request):
        """The web unit's own spool events, handed over: `spool.*` kinds, and the security events the unit raises itself
        (event_kinds.WEB_HANDOVER_SECURITY_KINDS: its role denials, F-093); the Hub gives the id, keeps the `at` and
        sets the actor (`device` for the phone web app, `connector` for the connector's tools; a security event's
        actor is always the unit's own pairing, the user it names is kept as the value `user`)."""
        body = await _json(request)
        items = body.get("events")
        if not isinstance(items, list) or len(items) > 500:
            raise BadRequest("events must be a list of at most 500 events", "events")
        device = request.state.device
        fallback = "device" if await run_in_threadpool(_is_intake_device, device) else "connector"
        batch = []
        for it in items:
            kind_of = str(it.get("kind", "")) if isinstance(it, dict) else ""
            if not (kind_of.startswith("spool.") or kind_of in event_kinds.WEB_HANDOVER_SECURITY_KINDS):
                raise BadRequest("the web unit may hand over spool.* events and its own denials only", "events")
            at = it.get("at")
            when = datetime.fromisoformat(alerts_api.parse_time(at).replace("Z", "+00:00")) if at else None
            actor = it.get("actor") if isinstance(it.get("actor"), dict) else {}
            if kind_of in event_kinds.WEB_HANDOVER_SECURITY_KINDS:
                data = {k: v for k, v in (it.get("data") or {}).items() if k != "user"} \
                    if isinstance(it.get("data"), dict) else {}
                if actor.get("name") or actor.get("id"):
                    data["user"] = str(actor.get("name") or actor.get("id"))[:64]
                batch.append((kind_of, it.get("subject") or {"type": "hub"},
                              {"type": "device", "id": str(device), "name": "web unit"}, data, when))
                continue
            kind = actor.get("type") if actor.get("type") in ("device", "connector") else fallback
            batch.append((it["kind"], it.get("subject") or {"type": "spool"},
                          {"type": kind, "id": str(actor.get("id") or device), "name": str(actor.get("name") or "")},
                          it.get("data") or {}, when))
        # all or none, and a resent hand-over writes nothing twice (events.write_many)
        written = await run_in_threadpool(events.write_many, [
            {"kind": k, "subject": sub, "actor": act, "data": data, "now": at} for k, sub, act, data, at in batch])
        return JSONResponse({"ok": True, "ids": written})

    @_authed
    async def alerts_get(request: Request):
        return JSONResponse(await run_in_threadpool(alerts_api.alerts_view))

    @_authed
    async def alerts_patch(request: Request):
        body = await _json(request)
        denied = await run_in_threadpool(_security_alerts_denied, request, body)
        if denied is not None:
            return denied
        try:
            return JSONResponse(await run_in_threadpool(alerts_api.save, body))
        except alerts_api.AlertsRefused as e:
            return JSONResponse({"error": "invalid", "message": str(e), "field": e.field}, 400)

    @_authed
    async def alerts_test(request: Request):
        """A test alert for the caller: nothing is stored; the caller's next `GET api/events` carries it as `test`
        (once, within 60 s). The caller is the Hub page's browser id (`client`) or the device of the token."""
        from . import http_body
        body = await http_body.read_json_any(request, http_body.SMALL_JSON_CAP, default={})
        client = str(body.get("client") or "").strip()[:80] if isinstance(body, dict) else ""
        caller = f"client:{client}" if client else f"device:{request.state.device}"
        return JSONResponse({"ok": True, "test": await run_in_threadpool(alerts_api.queue_test, caller)})

    @_authed
    async def spools_low(request: Request):
        return JSONResponse(await run_in_threadpool(alerts_api.low_view, sm))

    @_authed
    async def storage_use(request: Request):
        return JSONResponse(await run_in_threadpool(alerts_api.storage_view))

    @_authed
    async def event_undo(request: Request):
        try:
            event_id = int(request.path_params["id"])
        except (TypeError, ValueError):
            return _err(404, "not_found", "no such event")
        try:
            res = await run_in_threadpool(undo.undo_event, event_id, sm)
        except undo.EventNotFound as e:
            return _err(404, "not_found", str(e) or "no such event")
        except undo.UndoError as e:
            return _err(409, e.code, e.message)
        return JSONResponse(res)

    @_authed
    async def hub_get(request: Request):
        host = _caller_host(request)
        return JSONResponse(await run_in_threadpool(
            lambda: hub_view.build(host=host, this_device=request.state.device,
                                   getting_started=hub_view.getting_started_counts())))

    @_authed
    async def readers_web_seen(request: Request):
        body = await _json(request)
        return JSONResponse(await run_in_threadpool(reader_tokens.record_seen, body.get("readers")))

    @_authed
    async def health_get(request: Request):
        days = _number(request.query_params, "days")
        if days is None:
            days = 7
        if days not in (7, 30):
            raise BadRequest("days must be 7 or 30", "days")
        return JSONResponse(await run_in_threadpool(
            functools.partial(health.health_view, days=days, current_checks=_current_checks())))

    @_authed
    async def analytics_get(request: Request):
        months = _number(request.query_params, "months")
        if months is None:
            months = 12
        if not 1 <= months <= 13:
            raise BadRequest("months must be 1 to 13", "months")
        printer = (request.query_params.get("printer") or "").strip() or None
        return JSONResponse(await run_in_threadpool(
            functools.partial(analytics.view, months=months, printer=printer, sm=sm)))

    @_authed
    async def export_csv(request: Request):
        set_name = request.path_params["set"]
        q = request.query_params
        days = _number(q, "days", float)
        if days is not None and (not math.isfinite(days) or days <= 0):
            raise BadRequest("days must be positive", "days")
        printer = (q.get("printer") or "").strip() or None
        kw: dict = {"printer": printer, "sm": sm, "printers_mgr": printers}
        if days is not None:
            kw["days"] = days
        if set_name == "activity" and "enterprise" in on:
            if not await run_in_threadpool(_can_read_audit, request):
                kw["exclude_prefixes"] = _AUDIT_EVENT_PREFIXES
        try:
            kw["audit"] = audit_read.decide(getattr(request.state, "user", None), module_on="enterprise" in on,
                                            caller=await run_in_threadpool(_feed_caller, request))
            data = await run_in_threadpool(functools.partial(csv_io.export_csv, set_name, **kw))
        except csv_io.CsvError as e:
            return _err(e.status, e.code, str(e))
        return Response(
            data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{set_name}.csv"'},
        )

    async def _import_csv(request: Request, kind: str):
        raw_bytes = bytearray()
        async for chunk in request.stream():          # the Hub page's twin takes 5 MiB at most
            if len(raw_bytes) + len(chunk) > MAX_IMPORT_BYTES:
                return _err(413, "too_large", "the CSV file is larger than the Hub takes (5 MB at most)")
            raw_bytes.extend(chunk)
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise BadRequest("the CSV file must be UTF-8 text") from None
        dry_run = request.query_params.get("dry_run", "1").lower() not in ("0", "false", "no")
        try:
            if kind == "spools":
                res = await run_in_threadpool(
                    functools.partial(csv_io.import_spools, sm, raw_text, dry_run=dry_run, rules=rules()))
            else:
                res = await run_in_threadpool(
                    functools.partial(csv_io.import_locations, raw_text, dry_run=dry_run))
        except csv_io.CsvError as e:
            return _err(e.status, e.code, str(e))
        return JSONResponse(res)

    @_authed
    async def import_spools_route(request: Request):
        return await _import_csv(request, "spools")

    @_authed
    async def import_locations_route(request: Request):
        return await _import_csv(request, "locations")

    @_authed
    async def station_state(request: Request):
        client = await run_in_threadpool(station_client)
        if client is None:
            return _module_off("station")
        try:
            return JSONResponse(await run_in_threadpool(client.state))
        except StationUnreachable as e:
            log.warning("station: %s", e)
            return _err(503, "station_unreachable", "the intake station is not reachable")

    @_handle
    async def apk(request: Request):
        f = config.paths().opt / "app" / "filament-kit.apk"
        if not await run_in_threadpool(f.is_file):
            return _err(404, "not_found", "no app package is installed on this server")
        return FileResponse(f, media_type=APK_TYPE, filename="filament-kit.apk")

    async def http_error(request: Request, exc: HTTPException):
        return _http_error(exc)

    return Starlette(
        routes=[
            Route("/api/info", info),
            Route("/api/auth/login", auth_login, methods=["POST"]),
            Route("/api/auth/mfa/verify", auth_mfa_verify, methods=["POST"]),
            Route("/api/auth/mfa/enroll", auth_mfa_enroll, methods=["POST"]),
            Route("/api/auth/mfa/confirm", auth_mfa_confirm, methods=["POST"]),
            Route("/api/auth/change-password", auth_change_password, methods=["POST"]),
            Route("/api/auth/exchange", auth_exchange, methods=["POST"]),
            Route("/api/auth/factors/available", auth_factors_available, methods=["GET"]),
            Route("/api/auth/factor/begin", auth_factor_begin, methods=["POST"]),
            Route("/api/auth/factor/verify", auth_factor_verify, methods=["POST"]),
            Route("/api/auth/factors", auth_factors_list, methods=["GET"]),
            Route("/api/auth/factors/enrol/begin", auth_factor_enrol_begin, methods=["POST"]),
            Route("/api/auth/factors/enrol/confirm", auth_factor_enrol_confirm, methods=["POST"]),
            Route("/api/auth/factors/{credential_id}", auth_factor_revoke, methods=["DELETE"]),
            Route("/api/auth/factors/{credential_id}/revoke", auth_factor_revoke, methods=["POST"]),
            Route("/api/auth/step-up/begin", auth_step_up_begin, methods=["POST"]),
            Route("/api/auth/step-up/verify", auth_step_up_verify, methods=["POST"]),
            Route("/api/auth/logout", auth_logout, methods=["POST"]),
            Route("/api/auth/me", auth_me),
            Route("/api/auth/approver", auth_approver, methods=["POST"]),
            Route("/api/hub", hub_get),
            Route("/api/pair", pair, methods=["POST"]),
            Route("/api/pair", unpair, methods=["DELETE"]),
            *_gated([
                Route("/api/intake/read", intake_read, methods=["POST"]),
                Route("/api/intake/retry/{read_id}", intake_retry, methods=["POST"]),
                Route("/api/intake/cap/take", cap_take, methods=["POST"]),
                Route("/api/intake/cap/refund", cap_refund, methods=["POST"]),
                Route("/api/intake/orders", intake_orders),
            ], "ai_intake" if "ai_intake" in on or "local_intake" not in on else "local_intake", on),
            Route("/api/intake/add", intake_add, methods=["POST"]),  # adding by hand needs no AI (spec R 2.4)
            Route("/api/intake/share-corrections", intake_share_corrections),
            Route("/api/intake/history", _hist(history_list)),
            Route("/api/intake/history/{hid}", _hist(history_get)),
            Route("/api/intake/history/{hid}/photos/{n:int}", _hist(history_photo)),
            Route("/api/intake/history/{hid}/revise", _hist(history_revise), methods=["POST"]),
            Route("/api/intake/history/{hid}/apply", _hist(history_apply), methods=["POST"]),
            Route("/api/intake/history/{hid}/undo", _hist(history_undo), methods=["POST"]),
            Route("/api/label-reader/corrections", _corr(corrections_list)),
            Route("/api/label-reader/corrections/{cid}/remove", _corr(corrections_remove), methods=["POST"]),
            Route("/api/tags/{uid}", tag_lookup),
            Route("/api/spools", spool_search),
            Route("/api/spools/low", spools_low),
            Route("/api/filaments", filament_list),
            Route("/api/vendors", vendor_list),
            Route("/api/spools/{id:int}/link", spool_link, methods=["POST"]),
            Route("/api/spools/{id}/return", spool_return, methods=["POST"]),   # `{id}` as WEB_ROUTES spells it
            Route("/api/spools/{id:int}", spool_get),
            Route("/api/spools/{id:int}", spool_update, methods=["PATCH"]),
            Route("/api/locations", locations),
            Route("/api/storage", storage_list),
            Route("/api/storage-use", storage_use),
            Route("/api/events", events_get),
            Route("/api/events/web", events_web, methods=["POST"]),
            Route("/api/readers/web/seen", readers_web_seen, methods=["POST"]),
            Route("/api/events/{id}/undo", event_undo, methods=["POST"]),
            Route("/api/health", health_get),
            Route("/api/analytics", analytics_get),
            Route("/api/export/{set}.csv", export_csv),
            Route("/api/import/spools", import_spools_route, methods=["POST"]),
            Route("/api/import/locations", import_locations_route, methods=["POST"]),
            Route("/api/alerts", alerts_get),
            Route("/api/alerts", alerts_patch, methods=["PATCH"]),
            Route("/api/alerts/test", alerts_test, methods=["POST"]),
            Route("/app.apk", apk),
            Route("/api/station", station_state),
            Route("/api/station/hello", station_hello),
            Route("/api/station/pair-request", station_pair_request, methods=["POST"]),
            Route("/api/station/pair-request/{request_id}", station_pair_poll),
            Route("/api/station/pair-request/{request_id}/reveal", station_pair_reveal, methods=["POST"]),
            Route("/api/station/tag/{uid}", _flow(station_tag)),
            Route("/api/station/recognize", _flow(station_recognize), methods=["POST"]),
            Route("/api/station/save", _flow(station_save), methods=["POST"]),
            Route("/api/station/return", _flow(station_return), methods=["POST"]),
            *voice_tab.kit_routes(_authed),
            *languages_tab.kit_routes(_authed),
            *[Route(r.path, _authed(r.handler) if r.auth == "token" else r.handler, methods=[r.method])
              for r in labels.kit_routes(lambda: sm, config.load)],
            *_gated([*_printer_routes(printers), *_bridge_routes(printers, mapper, sm),
                     *camera.routes(camera_hub, _authed)],
                    "klipper" if "klipper" in on and "printers" not in on else "printers", on),
            *_gated(profiles_api.routes(_authed, sm), "presets", on),
            *_intake_web_app(cfg, sm, claude, (setup or {}).get("hosts")),
            *setup_page.routes(printers if on & {"printers", "klipper"} else None,
                               families={f for m, f in (("printers", "bambu"), ("klipper", "klipper")) if m in on},
                               mapper=mapper if "printers" in on else None,
                               spoolman=sm, camera_hub=camera_hub,
                               **(setup or {})),
        ],
        exception_handlers={HTTPException: http_error},
    )
