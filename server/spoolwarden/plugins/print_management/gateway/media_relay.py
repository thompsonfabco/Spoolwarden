"""Short-lived ticketed camera relay over bridge/camera without exposing backend URLs."""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import secrets
from threading import Lock
import time
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse

from .... import modules
from ....bridge import camera
from ....enterprise import store
from ....enterprise.store.repos import production_gateway_clients, production_gateway_status
from .. import service
from ..companion import auth as companion_auth
from .listener import enforce_client_policy
from .protocols.base import ProtocolError

log = logging.getLogger(__name__)  # Module logger; never names an endpoint, a printer or a ticket.

DEFAULT_TICKET_TTL_S = 60  # Default short-lived media ticket TTL in seconds.
MAX_TICKET_TTL_S = 900  # Maximum allowed media ticket TTL (15 minutes).
REVOCATION_POLL_S = 2.0  # Re-verify ticket/session every <=2s (under 5s revocation SLA).
FORBIDDEN_QUERY_KEYS = frozenset({"ticket", "token", "access_code", "key"})  # Query keys rejected to prevent log leaks.

_ticket_lock = Lock()  # Guards _issued_tickets.
_issued_tickets: dict[bytes, tuple[float, companion_auth.PrincipalProof, production_gateway_status.Binding]] = {}  # Ticket hash -> (monotonic expiry, who asked for it, confirmed binding at issue).


def _confirmed_binding(tx, endpoint_id: str) -> production_gateway_status.Binding | None:
    """The endpoint's binding when it names one printer, reviewed at the endpoint's current revision; else None."""
    context = production_gateway_status.status_context(tx, endpoint_id)
    if context is None:
        return None
    binding = production_gateway_status.binding_from_context(endpoint_id, context, ())
    return binding if binding.reason is None else None


def _viewer_grant(principal: companion_auth.PrincipalProof, endpoint_id: str, bound: bool):
    """What this principal may see now: the confirmed binding for the Hub's own cameras, True for another source,
    or False or None when the camera is refused."""
    def _verify_camera(tx, actor):
        if actor is None:
            return False
        if not production_gateway_clients.has_camera_permission(tx, endpoint_id):
            return False
        ep_info = production_gateway_clients.resolve_endpoint_target(tx, endpoint_id)
        if ep_info is None or not ep_info.get("enabled"):
            return False
        return _confirmed_binding(tx, endpoint_id) if bound else True

    try:
        return companion_auth.scoped_tx(
            principal,
            action="production.gateway.camera",
            min_level=1,
            op="camera",
            endpoint_id=endpoint_id,
            callback=_verify_camera,
        )
    except store.StoreBusy:     # not a refused camera: the caller says to try again
        raise
    except (store.PermissionDenied, store.StoreError, modules.ModuleError):
        return False


def _still(check) -> bool:
    """A running stream's re-check: a right that cannot be read now ends the stream, as a refused one does."""
    try:
        return bool(check())
    except store.StoreBusy:
        return False


def _remember_ticket(ticket_hash: bytes, ttl_seconds: int, principal: companion_auth.PrincipalProof,
                     binding: production_gateway_status.Binding) -> None:
    """Keep who a ticket was issued to and for which binding, so that both can be checked again while it is used."""
    now = time.monotonic()
    with _ticket_lock:
        for key in [key for key, entry in _issued_tickets.items() if entry[0] <= now]:
            del _issued_tickets[key]
        _issued_tickets[ticket_hash] = (now + ttl_seconds, principal, binding)


def _issued_ticket(raw_ticket: str) -> tuple[companion_auth.PrincipalProof, production_gateway_status.Binding] | None:
    """Who a ticket was issued to and its confirmed binding, or None (no binding at issue, or the Hub restarted)."""
    with _ticket_lock:
        entry = _issued_tickets.get(hashlib.sha256(raw_ticket.encode("utf-8")).digest())
    return entry[1:] if entry is not None else None


class GatewayCameraSource:
    """The Hub's camera sources for gateway viewers, opened only for the printer of a confirmed binding."""

    def __init__(self, hub: camera.Hub):
        self._hub = hub

    async def __call__(self, binding: production_gateway_status.Binding, verify_fn) -> StreamingResponse:
        """Count a viewer in and stream while verify_fn() holds and the printer keeps this camera source."""
        printer = binding.source
        src = await camera.open_viewer(self._hub, printer)
        return camera._ViewerStream(
            relay_camera_frames(frame_iter=camera._frames(self._hub, src),
                                verify_fn=lambda: self._hub.serves(printer, src) and verify_fn()),
            functools.partial(self._hub.release, printer),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "private, no-store"},
        )


def _capability_enabled(cap: str) -> bool:
    fn = getattr(service, "capability_enabled", None)
    if callable(fn):
        return bool(fn(cap))
    try:
        service.require_capability(cap)
        return True
    except Exception:
        return False


def _reply(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})


def issue_ticket_for_endpoint(
    principal: companion_auth.PrincipalProof,
    endpoint_id: str,
    *,
    ttl_seconds: int = DEFAULT_TICKET_TTL_S,
) -> tuple[int, dict]:
    """Issue a short-lived opaque media ticket bound to endpoint and principal."""
    if isinstance(ttl_seconds, bool) or not (1 <= int(ttl_seconds) <= MAX_TICKET_TTL_S):
        return 422, {"error": "invalid_ttl"}
    raw_ticket = f"fkcam_{secrets.token_urlsafe(32)}"
    ticket_hash = hashlib.sha256(raw_ticket.encode("utf-8")).digest()

    def _run(tx, _actor):
        issued = production_gateway_clients.issue_media_ticket(
            tx,
            ticket_hash=ticket_hash,
            endpoint_id=endpoint_id,
            ttl_seconds=int(ttl_seconds),
        )
        return issued, _confirmed_binding(tx, endpoint_id) if issued.get("outcome") == "ok" else None

    try:
        res, binding = companion_auth.scoped_write_tx(
            principal,
            action="production.gateway.camera",
            min_level=1,
            op="camera",
            endpoint_id=endpoint_id,
            callback=_run,
        )
    except store.PermissionDenied:
        return 403, {"error": "forbidden"}
    except store.StoreBusy as exc:
        return 503, {"error": "ent_db_unavailable", "reason": exc.reason}
    except (modules.ModuleError, store.StoreError):
        return 503, {"error": "unavailable"}

    outcome = res.get("outcome")
    if outcome == "ok":
        if binding is not None and binding.revision == res["endpoint_revision"]:
            _remember_ticket(ticket_hash, int(ttl_seconds), principal, binding)
        return 201, {
            "ticket": raw_ticket,
            "endpoint_id": endpoint_id,
            "endpoint_revision": res["endpoint_revision"],
            "expires_at": res["expires_at"],
        }
    if outcome in ("denied", "not_found", "conflict"):
        code = 403 if outcome == "denied" else (404 if outcome == "not_found" else 409)
        return code, {"error": outcome}
    return 422, {"error": outcome or "invalid_ticket_request"}


def verify_ticket(raw_ticket: str, endpoint_id: str) -> dict | None:
    """Verify an opaque X-Media-Ticket against PostgreSQL without exposing backend details."""
    if not raw_ticket or not raw_ticket.startswith("fkcam_"):
        return None
    ticket_hash = hashlib.sha256(raw_ticket.encode("utf-8")).digest()
    try:
        with store.get("service").read.task("status") as tx:
            return production_gateway_clients.verify_media_ticket(
                tx,
                ticket_hash=ticket_hash,
                endpoint_id=endpoint_id,
            )
    except store.StoreBusy:     # not a ticket that does not hold
        raise
    except (store.StoreError, modules.ModuleError):
        return None


async def relay_camera_frames(
    *,
    frame_iter,
    verify_fn,
    poll_interval_s: float = REVOCATION_POLL_S,
):
    """Yield sanitized camera chunks while verify_fn() remains valid (closes <=5s on revoke)."""
    last_check = 0.0
    loop = asyncio.get_running_loop()
    it = frame_iter.__aiter__()
    wait_timeout = poll_interval_s if poll_interval_s > 0 else REVOCATION_POLL_S
    # The read of the next frame stays pending across checks: cancelling it on a timeout (wait_for) would end
    # an async generator source, so a camera that pauses longer than one check would close a valid stream.
    pending = None
    try:
        while True:
            now = loop.time()
            if last_check == 0.0 or now - last_check >= poll_interval_s:
                ok = await run_in_threadpool(verify_fn)
                last_check = loop.time()
                if not ok:
                    return
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait((pending,), timeout=wait_timeout)
            if not done:
                ok = await run_in_threadpool(verify_fn)
                last_check = loop.time()
                if not ok:
                    return
                continue
            ready, pending = pending, None
            try:
                chunk = ready.result()
            except StopAsyncIteration:
                return
            yield chunk
    finally:
        if pending is not None:
            pending.cancel()


def _authenticate_bearer_header(request) -> companion_auth.PrincipalProof | None:
    """Self-authenticate Authorization: Bearer tokens when GET /camera is mounted with auth_policy='public'."""
    auth_hdr = request.headers.get("authorization") or ""
    if not auth_hdr.lower().startswith("bearer "):
        return None
    raw_tok = auth_hdr[7:].strip()
    if not raw_tok:
        return None
    from ....api import middleware as api_middleware

    client_ip = getattr(request.state, "client_ip", None)
    if client_ip is None and getattr(request, "client", None) is not None:
        client_ip = request.client.host
    mtls_verified = bool(getattr(request.state, "mtls_verified", False))
    token_hash = hashlib.sha256(raw_tok.encode("utf-8")).digest()
    if raw_tok.startswith("fka_"):
        sa, _sa_principal = api_middleware._verify_service_account_token(raw_tok, client_ip or "")
        if sa is None:
            return None
        owner = sa.get("owner_id")
        return companion_auth.PrincipalProof(
            token_hash=token_hash,
            principal_kind="service_account",
            principal_id=str(sa["id"]),
            owner_id=str(owner) if owner else None,
            client_ip=client_ip,
            mtls_verified=mtls_verified,
        )
    user, _principal, _err = api_middleware._verify_enterprise_token(raw_tok)
    if user is None:
        return None
    return companion_auth.PrincipalProof(
        token_hash=token_hash,
        principal_kind="user",
        principal_id=str(user["id"]),
        owner_id=str(user["id"]),
        client_ip=client_ip,
        mtls_verified=mtls_verified,
    )


async def _enforce_sa_camera_policy(principal: companion_auth.PrincipalProof) -> JSONResponse | None:
    """Enforce binding enabled/revoked state, mTLS, and rate limit for service-account camera callers."""
    if principal.principal_kind != "service_account":
        return None

    def _load_sa_meta():
        with store.get("service").read.task("production_gateway") as rtx:
            return production_gateway_clients.find_binding_for_service_account(rtx, principal.principal_id)

    try:
        binding_meta = await run_in_threadpool(_load_sa_meta)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (store.StoreError, modules.ModuleError):
        return _reply({"error": "unavailable"}, 503)
    if not binding_meta or not binding_meta.get("enabled", True) or binding_meta.get("revoked_at") is not None:
        return _reply({"error": "forbidden"}, 403)
    try:
        enforce_client_policy(principal, binding_meta)
    except ProtocolError as exc:
        return _reply({"error": exc.error_code}, exc.status_code)
    return None


async def handle(request) -> JSONResponse | StreamingResponse:
    """HTTP handler for GET/POST /api/production/v1/gateway/endpoints/{id}/camera."""
    try:
        return await _handle(request)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)


async def _handle(request) -> JSONResponse | StreamingResponse:
    if not _capability_enabled("native_slicer"):
        return _reply({"error": "not_found"}, 404)
    if any(k.lower() in FORBIDDEN_QUERY_KEYS for k in request.query_params):
        return _reply({"error": "query_credentials_forbidden"}, 422)
    try:
        endpoint_id = str(UUID(request.path_params["id"]))
    except (KeyError, ValueError):
        return _reply({"error": "not_found"}, 404)

    if request.method == "POST":
        principal = companion_auth.proof(request)
        if principal is None:
            return _reply({"error": "unauthorized"}, 401)
        denied = await _enforce_sa_camera_policy(principal)
        if denied is not None:
            return denied
        status, payload = await run_in_threadpool(issue_ticket_for_endpoint, principal, endpoint_id)
        return _reply(payload, status)

    camera_source = getattr(request.app.state, "gateway_camera_source", None)
    bound = isinstance(camera_source, GatewayCameraSource)  # the Hub's own cameras need a confirmed printer binding
    binding = None
    ticket_hdr = request.headers.get("x-media-ticket")
    if ticket_hdr:
        verified = await run_in_threadpool(verify_ticket, ticket_hdr, endpoint_id)
        if verified is None:
            return _reply({"error": "unauthorized"}, 401)
        ticket_ok = lambda: verify_ticket(ticket_hdr, endpoint_id) is not None
        verify_fn = lambda: _still(ticket_ok)
        issued = _issued_ticket(ticket_hdr) if bound else None
        if issued is not None:
            # the ticket SQL knows the endpoint revision only: a recovery hold shows in the binding, read again here
            principal, binding = issued
            holds = lambda: ticket_ok() and _viewer_grant(principal, endpoint_id, bound) == binding
            if not await run_in_threadpool(holds):
                return _reply({"error": "forbidden"}, 403)
            verify_fn = lambda: _still(holds)
    else:
        principal = companion_auth.proof(request)
        if principal is None:
            principal = await run_in_threadpool(_authenticate_bearer_header, request)
        if principal is None:
            return _reply({"error": "unauthorized"}, 401)
        denied = await _enforce_sa_camera_policy(principal)
        if denied is not None:
            return denied

        check = functools.partial(_viewer_grant, principal, endpoint_id, bound)
        granted = await run_in_threadpool(check)
        if not granted:
            return _reply({"error": "forbidden"}, 403)
        binding = granted if bound else None
        # a stream stays tied to the binding it was opened for, not to whatever the endpoint points at later
        verify_fn = lambda: _still(lambda: check() == granted)

    if camera_source is None:
        return _reply({"error": "camera_unavailable"}, 503)
    if bound:
        if binding is None:
            return _reply({"error": "forbidden"}, 403)
        try:
            return await camera_source(binding, verify_fn)
        except Exception as exc:  # noqa: BLE001 - the reply never says which printer, address or fault it was
            log.warning("gateway camera: cannot open the source (%s)", type(exc).__name__)
            return _reply({"error": "camera_unavailable"}, 503)

    frames = camera_source(endpoint_id)
    return StreamingResponse(
        relay_camera_frames(frame_iter=frames, verify_fn=verify_fn),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "private, no-store"},
    )
