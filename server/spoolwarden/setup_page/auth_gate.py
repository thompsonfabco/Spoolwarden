"""Setup page authentication gate, setup-code grants, RBAC, and step-up checks."""
from __future__ import annotations

import contextvars
from datetime import datetime, timezone
import html
import time

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from .. import config, datastore_mode, demo, languages, modules, setup_code, trusted
from ..enterprise import policy, rbac, sessions
from .proxy import Refused, _load_admin_allowlist
from .shell_html import HEADERS, come_back


NEED_CODE = "this change needs the setup code (shown when the kit was installed; at the server: sudo spoolwarden setup-code)"
DB_UNAVAILABLE_HEADERS = {"Cache-Control": "no-store", "Retry-After": "30"}
_STEP_UP_KEYS = ("options", "max_age_s", "required_aal", "pending_ref")

_CLIENT: contextvars.ContextVar[str] = contextvars.ContextVar("setup_client", default="?")
_ENTERPRISE_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("setup_enterprise_session", default="")
_SETUP_CODE_GRANT: contextvars.ContextVar[str] = contextvars.ContextVar("setup_code_grant_ref", default="")
_UNLOCK_CODE: contextvars.ContextVar[str] = contextvars.ContextVar("_UNLOCK_CODE", default="")
_JOB_RUN: contextvars.ContextVar[dict | None] = contextvars.ContextVar("setup_job_run", default=None)   # the job this request started, as the helper named it


def current_setup_code_grant() -> str:
    """Return the per-request 60 s setup-code grant_ref bound to the current request, or empty string."""
    return _SETUP_CODE_GRANT.get()


def _outage_words(request: Request | None):
    """(key, English) -> the sentence in the browser's language; English without a request."""
    from ..station.page import catalogue_text
    if request is None:
        return catalogue_text
    return lambda key, english: languages.request_text(request, key, english)


def _root_recovery_hint(exc: BaseException | None = None, *, unanswered: bool = False,
                        request: Request | None = None) -> str:
    """Keep the network refusal separate from the command the owner can run on the Hub. The start of the database is
    named when the failure in hand, `exc` or `unanswered`, says that it gave no answer."""
    from .. import datastore_mode, enterprise
    if datastore_mode.switch_on_refusal():    # nothing to recover: the switch-on's own sentence names what to do
        return ""
    try:
        if not enterprise.auth_enabled():
            return ""
    except (OSError, ValueError, AttributeError):
        # A settings error must not mask the original storage refusal.
        return ""
    from .. import database_ask
    start = f" {database_ask.START_FIX}." if (unanswered or database_ask.unanswered(exc)) and database_ask.hubs_own_database() else ""
    return start + " " + _outage_words(request)(
        "ent_db_recovery_hint",
        "Emergency access requires a root terminal on the Hub. "
        "At its keyboard or over SSH, run sudo {command} datastore verify. "
        "Once the database is available, recover access with sudo {command} enterprise reset-password <username> "
        "or, if no administrator exists, sudo {command} enterprise create-admin <username>.")


def _db_unavailable_banner(exc: BaseException | None = None, *, rights: bool = False, unanswered: bool = False,
                           request: Request | None = None) -> str:
    if datastore_mode.switch_on_refusal():
        return datastore_mode.db_unavailable_text("")
    if rights or exc is not None and _rights_refused(exc):
        from ..enterprise.store import refused
        return refused.sign_in_words()
    return _outage_words(request)(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    ) + _root_recovery_hint(exc, unanswered=unanswered, request=request)


def _rights_refused(exc: BaseException) -> bool:
    try:
        from ..enterprise.store.errors import rights_refused
    except ImportError:
        return False
    return rights_refused(exc)


def _busy_reason(exc: BaseException | None) -> str | None:
    try:
        from ..enterprise.store.errors import busy_reason
    except ImportError:
        return None
    return busy_reason(exc) if exc is not None else None


def _db_busy_banner(request: Request | None = None) -> str:
    return _outage_words(request)("ent_db_busy", "Enterprise database is busy. Try again.")


def db_unavailable_headers(exc: BaseException | None = None) -> dict[str, str]:
    """The headers of a 503 `ent_db_unavailable`: a busy database is tried again sooner than one that is down."""
    return {**DB_UNAVAILABLE_HEADERS, "Retry-After": "2"} if _busy_reason(exc) else DB_UNAVAILABLE_HEADERS


def db_unavailable_page_text(exc: BaseException | None = None, request: Request | None = None) -> str:
    """The banner as a page shows it: with the reason and the action when the Hub settings are lost too."""
    if _busy_reason(exc):
        return _db_busy_banner(request)
    return datastore_mode.db_unavailable_text(_db_unavailable_banner(exc, request=request))


def db_unavailable_body(exc: BaseException | None = None) -> dict[str, str]:
    """The JSON body of every 503 `ent_db_unavailable` of the setup page and console; a busy `exc` adds its reason.
    For a switch-on it is the mode refusal's body."""
    switch = datastore_mode.switch_on_refusal()
    if switch is not None:
        fields = datastore_mode.refusal_fields(switch)
        return {"error": fields["message"], **fields}
    reason = _busy_reason(exc)
    if reason:
        return {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_busy_banner(), "reason": reason}
    return {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": _db_unavailable_banner(exc),
            **datastore_mode.db_unavailable_fields()}


def asset_unavailable(exc: BaseException) -> Response:
    """The 503 of a static file while the network policy cannot be read: no body, unless the settings are lost too."""
    if datastore_mode.db_unavailable_fields():
        return _store_error_json(exc) or Response(status_code=503)
    return Response(status_code=503)


def db_unavailable_reply(request: Request, *, page: bool = False, exc: BaseException | None = None) -> Response:
    if page and "text/html" in (request.headers.get("accept") or "").lower():
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>Sign in</title>{come_back(request.url.query)}</head>"
            f"<body><main><p>{html.escape(db_unavailable_page_text(exc, request))}</p></main></body></html>",
            503,
            headers={**HEADERS, **db_unavailable_headers(exc)},
        )
    return JSONResponse(db_unavailable_body(exc), 503, headers=db_unavailable_headers(exc))


def _grant_denied_text() -> str:
    from ..station.page import catalogue_text
    return catalogue_text(
        "ent_setup_code_grant_denied",
        "This change is not allowed with the setup code. Sign in with an account that may make it.",
    )


def _is_store_unavailable(exc: BaseException) -> bool:
    try:
        from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
        return (isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError))
                or _busy_reason(exc) is not None)
    except ImportError:
        return False


def _helper_refusal_json(fields: dict[str, str]) -> JSONResponse:
    return JSONResponse({"error": fields["code"], **fields, "message": fields["message"] + _root_recovery_hint()},
                        503, headers={"Cache-Control": "no-store"})


def _store_error_json(exc: BaseException) -> JSONResponse | None:
    refused = datastore_mode.refusal_from(exc)     # a database mode refusal: 503 with its reason
    if refused is not None:
        from ..share_corrections import DeleteRefused
        from .refusal_log import log_datastore_refusal
        log_datastore_refusal("setup page: ", refused)
        fields = datastore_mode.refusal_fields(refused)
        partial = getattr(exc, "partial", None)  # an add that stopped part-way keeps the spools it already made
        extra = {"partial_spool_ids": list(partial.spool_ids)} if partial is not None else {}
        if isinstance(refused, DeleteRefused):
            fields["message"] = f"{refused.progress()} The setting was not changed. {fields['message']}"
            extra.update(deleted=refused.done, waiting=refused.total - refused.done, changed=False)
        return JSONResponse({"error": fields["message"] + _root_recovery_hint(exc), **fields, **extra}, 503,
                            headers={"Cache-Control": "no-store"})
    try:
        from ..enterprise.store.errors import PermissionDenied, RoleCheckError, SchemaIncompatibleError, StoreUnavailable
    except ImportError:
        StoreUnavailable = SchemaIncompatibleError = RoleCheckError = PermissionDenied = ()  # type: ignore[assignment]
    try:
        from ..enterprise.auth.helper_client import HelperRefused
    except ImportError:
        HelperRefused = ()  # type: ignore[assignment]
    if ((StoreUnavailable and isinstance(exc, StoreUnavailable)) or (RoleCheckError and isinstance(exc, RoleCheckError))
            or _busy_reason(exc) or _rights_refused(exc)):
        return JSONResponse(db_unavailable_body(exc), 503, headers=db_unavailable_headers(exc))
    if SchemaIncompatibleError and isinstance(exc, SchemaIncompatibleError):
        return JSONResponse(
            {"error": "schema_incompatible", "code": "schema_incompatible", "message": str(exc) or "schema_incompatible"},
            503,
            headers={"Cache-Control": "no-store"},
        )
    if PermissionDenied and isinstance(exc, PermissionDenied):
        return JSONResponse(
            {"error": "session_expired", "code": "session_expired", "message": "your session has expired; sign in again"},
            401,
            headers={"Cache-Control": "no-store"},
        )
    if HelperRefused and isinstance(exc, HelperRefused):
        if exc.status == 503:
            fields = exc.datastore_fields()
            if fields is not None:
                return _helper_refusal_json(fields)
            code = exc.code or "ent_db_unavailable"
            if code == "ent_db_unavailable":
                headers = db_unavailable_headers(exc) if _busy_reason(exc) else {"Cache-Control": "no-store"}
                return JSONResponse(db_unavailable_body(exc), 503, headers=headers)
            msg = exc.error or "service unavailable"
            return JSONResponse({"error": code, "code": code, "message": msg}, 503, headers={"Cache-Control": "no-store"})
        extra = dict(exc.extra)
        headers = {"Cache-Control": "no-store"}
        if exc.status == 429 and extra.get("wait_s"):
            headers["Retry-After"] = str(max(1, int(extra["wait_s"])))
        return JSONResponse(
            {"error": exc.code or exc.error or "forbidden", "code": exc.code or "forbidden", "message": exc.error or "", **extra},
            exc.status,
            headers=headers,
        )
    return None


def _public_policy():
    from ..enterprise import store
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable
    try:
        return store.get("service").read.public_policy()
    except StoreUnavailable:
        if break_glass.is_active():
            return None
        raise


def _toggles_from_public(pub) -> dict[str, bool]:
    toggles = {k: (k in pub.toggles_on) for k in policy.TOGGLE_KEYS}
    for k in pub.toggles_on:
        toggles[k] = True
    toggles["admins_local_only"] = bool(pub.admins_local_only)
    try:
        from ..enterprise.store import break_glass
        toggles = break_glass.overlay_toggles(toggles)
    except ImportError:
        pass
    return toggles


def _fallback_effective_from_public(pub, toggles: dict[str, bool]) -> bool:
    if not bool(toggles.get("setup_code_fallback", True)):
        return False
    if not bool(pub.active_admin_exists):
        return True
    return policy.SETUP_CODE_FALLBACK_AFTER_ADMIN


def _principal_from_session_dict(sess: dict, perms: dict[str, int]):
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
        id=str(sess.get("user_id") or sess.get("id") or ""),
        username=str(sess.get("username") or ""),
        role_id=str(sess.get("role") or ""),
        admin_class=bool(sess.get("role_admin_class")),
        assurance=Assurance(
            amr=tuple(sess.get("amr") or ()),
            aal=aal,
            phishing_resistant=bool(sess.get("phishing_resistant")),
            auth_time=auth_dt,
        ),
        session_id=str(sess.get("id") or ""),
        source=str(sess.get("source") or "local"),
        auth_method=str(sess.get("auth_method") or "local"),
        restrictions=tuple(sess.get("restrictions") or ()),
        sealed=bool(sess.get("sealed")),
        permissions=dict(perms or {}),
    )


def _setup_code_principal(admin_level: bool):
    from ..enterprise.auth.types import Principal
    perms = rbac.effective_permissions("administrator") if admin_level else {}
    return Principal.from_setup_code(bool(admin_level), perms)


class GrantRefused(Exception):
    """The database refused the request's setup-code grant (`ctx.begin_setup_code` false: unknown or expired)."""


def run_under_setup_code_grant(grant_ref: str, fn, *, write: bool = True, client: str | None = None):
    import hashlib
    from ..enterprise import store
    from ..enterprise.store.errors import PermissionDenied
    if not isinstance(grant_ref, str) or not grant_ref:
        raise GrantRefused("no setup code grant for this request")
    grant_hash = hashlib.sha256(grant_ref.encode("utf-8")).digest()
    who = client if client is not None else _CLIENT.get()
    st = store.get("service")
    entered = False
    try:
        if write:
            if st.write is None:
                raise GrantRefused("this process has no write handle")
            with st.write.setup_code(grant_hash, who) as tx:
                entered = True
                return fn(tx)
        with st.read.setup_code(grant_hash, who) as (tx, ok):
            if not ok:
                raise GrantRefused("setup code grant rejected by ctx.begin_setup_code")
            entered = True
            return fn(tx)
    except PermissionDenied as exc:
        if entered:
            raise
        raise GrantRefused(str(exc)) from exc


_ADMIN_ALLOWLIST_PREFIXES = (
    "/setup/api/enterprise/",
    "/setup/api/logs",
    "/setup/api/job/unit",
    "/setup/api/report",
    "/setup/api/export/enterprise_activity.csv",
    "/setup/api/import",
    "/setup/api/events",
    "/setup/api/devices",
    "/setup/api/device/",
    "/setup/api/remote/firewall",
)

_ADMIN_WRITE_PREFIXES = (
    "/setup/api/settings",
    "/setup/api/modules",
    "/setup/api/backups",
    "/setup/api/updates",
    "/setup/api/trust",
    "/setup/api/setup-code",
    "/setup/api/pair",
    "/setup/api/restore",
    "/setup/api/job",
    "/setup/api/apply",
    "/setup/api/mode",
    "/setup/api/passphrase",
    "/setup/api/key",
    "/setup/api/local_intake_token",
)


def is_admin_allowlist_path(path: str, method: str) -> bool:
    return (
        path.startswith(_ADMIN_ALLOWLIST_PREFIXES)
        or path == "/setup/api/printers"
        or path.startswith("/setup/api/printers/")
        or path == "/setup/api/readers"
        or path.startswith("/setup/api/readers/")
        or (method not in ("GET", "HEAD", "OPTIONS") and path.startswith(_ADMIN_WRITE_PREFIXES))
    )


async def check_admin_allowlist(page, request: Request) -> JSONResponse | None:
    allowlist = await anyio.to_thread.run_sync(_load_admin_allowlist)
    if not await anyio.to_thread.run_sync(page._admin_ip_allowed, request, allowlist):
        return JSONResponse({"error": "admin_ip_denied"}, 403)
    return None
