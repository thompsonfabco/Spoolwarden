"""Unified kit-side client for communicating with the root setup helper."""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from ...envnames import env_for_old
from ..store.errors import UNCONFIRMED_CODE, UNCONFIRMED_TEXT, note_unconfirmed

if TYPE_CHECKING:
    from .signin import SignInOutcome

log = logging.getLogger("spoolwarden.enterprise.auth.helper_client")

DEFAULT_SOCKET_PATH = "/run/filament-kit-setup/setup.sock"
_MAX_REPLY_BYTES = 8 * 1024 * 1024     # a SCIM Groups list carries every member; pages elsewhere stay far below
_TRANSPORT_LOCK = threading.RLock()
_TRANSPORT: Callable[[dict[str, Any]], dict[str, Any]] | None = None

# The helper's operations that change nothing that is kept, from their code. Every other one, also one added later and
# not classed here, counts as writing.
READING_OPS = frozenset({
    "backup_assurance", "backup_last", "backup_list", "backup_open", "cert_info", "enterprise_approver_check",
    "enterprise_get", "enterprise_sso_status", "inventory_source_probe", "journal", "report_open", "station_pairing",
    "trust_list", "trust_status",
})
# operations that read only for some values of one field: op -> (the field, those values)
READING_ACTIONS = {
    "enterprise_ldap_sync_op": ("action", ("accounts",)),
    "enterprise_role_op": ("action", ("list",)),
    "enterprise_scim_op": ("action", ("auth", "get", "groups", "list")),
    "enterprise_service_account_op": ("action", ("list",)),
    "enterprise_user_op": ("action", ("list", "list_credentials")),
    "inventory_api_clients": ("change", ("list",)),
}


# Whether the web request under way only reads (GET, HEAD); api/commit_unknown.py sets it.
READ_REQUEST: ContextVar[bool] = ContextVar("read_request", default=False)


def writes(req: dict[str, Any]) -> bool:
    """Whether the helper request `req` may change something that is kept."""
    op = req.get("op")
    if op == "check" and READ_REQUEST.get():    # a read's code check: all it keeps is a grant of one minute
        return False
    if op in READING_OPS:
        return False
    field, values = READING_ACTIONS.get(op, ("", ()))
    return req.get(field) not in values


class HelperRefused(RuntimeError):
    """Raised when the root helper is unreachable or refuses an operation."""

    def __init__(
        self,
        status: int,
        error: str,
        *,
        code: str = "",
        extra: dict[str, Any] | None = None,
        never_reached: bool = False,
    ) -> None:
        super().__init__(str(error))
        self.never_reached = never_reached  # the question never reached the helper: nothing was checked
        self.status = int(status)
        self.error = str(error)
        self.code = str(code or "")
        self.extra = dict(extra or {})

    def datastore_fields(self) -> dict[str, str] | None:
        """Return public refusal fields without the helper's diagnostic or unrelated reply data."""
        from ... import datastore_mode

        if self.status != 503 or self.code != datastore_mode.REFUSAL_CODE:
            return None
        reason = self.extra.get("reason")
        if not isinstance(reason, str) or reason not in datastore_mode.REASONS:
            return None
        action = self.extra.get("action")
        return datastore_mode.refusal_fields(datastore_mode.DatastoreRefused(
            reason, mode=str(self.extra.get("mode") or ""), action=action if isinstance(action, str) else None,
        ))


def root_process() -> bool:
    """True only as root (the setup helper, the root command line): the one OS user `pg_ident` maps to the helper's
    database roles. The kit server is never root, so code it can run opens `store.get("helper")` only behind this."""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def require_root(what: str) -> None:
    """Fail closed before a helper-role store path when not root: the kit server asks the helper over its socket."""
    if not root_process():
        from ..store.errors import PermissionDenied

        raise PermissionDenied(f"{what} is the root helper's; the kit server asks the helper for it")


def set_transport(fn: Callable[[dict[str, Any]], dict[str, Any]] | None) -> None:
    """Install or clear a test transport callable receiving the JSON request dict."""
    global _TRANSPORT
    with _TRANSPORT_LOCK:
        _TRANSPORT = fn


def _unix_call(req: dict[str, Any], timeout: float) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise HelperRefused(
            503,
            "setup helper Unix socket is not available on this platform",
            code="helper_unavailable",
            never_reached=True,
        )
    sock_path = env_for_old("FK_SETUP_SOCKET", DEFAULT_SOCKET_PATH)
    sent = False    # whether the whole request went out
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(float(timeout))
            sock.connect(sock_path)
            payload = json.dumps(req).encode("utf-8") + b"\n"
            sock.sendall(payload)
            sent = True
            sock.shutdown(socket.SHUT_WR)
            buf = bytearray()
            while len(buf) <= _MAX_REPLY_BYTES:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) > _MAX_REPLY_BYTES:
                raise ValueError("helper reply exceeded size limit")
            if not buf:
                raise ValueError("helper returned empty reply")
        reply = json.loads(buf.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError("helper reply is not a JSON object")
        return reply
    except HelperRefused:
        raise
    except (OSError, ValueError, UnicodeDecodeError, AttributeError) as exc:
        log.error("enterprise auth helper_client: helper call failed (%s)", type(exc).__name__)
        if sent and writes(req):
            raise _unconfirmed() from exc
        raise HelperRefused(
            503,
            "the setup helper is unavailable",
            code="helper_unavailable",
            never_reached=not sent,
        ) from exc


def _unconfirmed(error: str = UNCONFIRMED_TEXT, extra: dict[str, Any] | None = None) -> HelperRefused:
    """The refusal for a change that may have been stored. Inside the Hub it stays a 503; a code or password that was
    asked about counts as an attempt all the same (the helper may have checked it), and the note makes the request's answer say it (api/commit_unknown.py)."""
    note_unconfirmed()
    return HelperRefused(503, error, code=UNCONFIRMED_CODE, extra=extra)


def _forward_reply_events(reply: dict[str, Any]) -> None:
    """Forward Enterprise-OFF base-install reply events to helper.store_reply_events."""
    if "events" not in reply:
        return
    from ...helper import tx

    tx.store_reply_events(reply)


def call(
    op: str,
    fields: dict[str, Any] | None = None,
    *,
    client: str = "",
    enterprise_session: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send an operation to the root setup helper and return its JSON reply on success."""
    if not isinstance(op, str) or not op.strip():
        raise HelperRefused(400, "helper operation name is required", code="bad_request")
    req: dict[str, Any] = dict(fields) if fields else {}
    req["op"] = op
    if client:
        req["client"] = client
    if enterprise_session:
        req["enterprise_session"] = enterprise_session

    with _TRANSPORT_LOCK:
        transport = _TRANSPORT

    if transport is not None:
        try:
            reply = transport(req)
            if not isinstance(reply, dict):
                raise ValueError("helper transport did not return a dict")
        except HelperRefused:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise HelperRefused(
                503,
                "the setup helper is unavailable",
                code="helper_unavailable",
            ) from exc
    else:
        reply = _unix_call(req, timeout)

    # Preserve the Enterprise-OFF reply-event channel before inspecting ok/status.
    _forward_reply_events(reply)

    raw_status = reply.get("status")
    try:
        status = int(raw_status) if raw_status is not None else (200 if reply.get("ok") else 500)
    except (TypeError, ValueError):
        status = 500

    extra = {k: v for k, v in reply.items() if k not in ("ok", "status", "error", "code")}
    if reply.get("code") == UNCONFIRMED_CODE:
        raise _unconfirmed(str(reply.get("error") or UNCONFIRMED_TEXT), extra)
    if status == 503:
        code = str(reply.get("code") or "helper_unavailable")
        error = str(reply.get("error") or "the setup helper is unavailable")
        raise HelperRefused(503, error, code=code, extra=extra)
    if not reply.get("ok"):
        code = str(reply.get("code") or "")
        error = str(reply.get("error") or "helper refused request")
        raise HelperRefused(status, error, code=code, extra=extra)
    return reply


def map_refusal_to_outcome(exc: HelperRefused) -> SignInOutcome:
    """Map a HelperRefused exception into a uniform SignInOutcome refusal."""
    from .signin import SignInOutcome

    status = int(exc.status)
    if status == 503:
        from ... import database_ask
        from ..store.errors import busy_reason, rights_refused

        return SignInOutcome(
            state="REFUSED",
            http_status=503,
            error_code=exc.code or "ent_db_unavailable",
            datastore_refusal=exc.datastore_fields(),
            busy_reason=busy_reason(exc) or "",
            rights_refused=rights_refused(exc),
            unanswered=database_ask.unanswered(exc),
        )
    if status == 429:
        raw_wait = exc.extra.get("wait_s")
        if raw_wait is None:
            raw_wait = exc.extra.get("retry_after")
        try:
            retry_after = max(0, int(raw_wait or 0))
        except (TypeError, ValueError):
            retry_after = 0
        return SignInOutcome(
            state="REFUSED",
            http_status=429,
            error_code=exc.code or "rate_limited",
            retry_after_s=retry_after,
        )
    if status == 403:
        return SignInOutcome(
            state="REFUSED",
            http_status=403,
            error_code=exc.code or "forbidden",
        )
    if status == 401:
        return SignInOutcome(
            state="REFUSED",
            http_status=401,
            error_code=exc.code or "invalid_credentials",
        )
    if status == 400:
        return SignInOutcome(
            state="REFUSED",
            http_status=400,
            error_code=exc.code or "bad_request",
        )
    return SignInOutcome(
        state="REFUSED",
        http_status=status if 400 <= status <= 599 else 500,
        error_code=exc.code or "helper_error",
    )
