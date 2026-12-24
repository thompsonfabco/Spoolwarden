"""Dedicated authenticated native gateway listener, TLS/Host/mTLS/Origin checks, and session registry."""
from __future__ import annotations

from dataclasses import dataclass
import ssl
from threading import Lock
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .... import http_body, modules
from ....enterprise import store
from ....enterprise.store.repos import production_gateway_clients, production_gateway_qualification
from .. import admission_anchor, service
from ..companion import auth as companion_auth
from ..companion.identity import RateLimiter
from .parser import MAX_JSON_BYTES, ParserRejection, parse_profile_request, validate_host_header
from .protocols import get_adapter
from .protocols.base import ProtocolError

_RATE_LIMITER = RateLimiter()  # Shared per-service-account request rate limiter.
# Map native route operations to (permission_key, min_level) for ctx.production_effective_actor.
_NATIVE_OP_PERMISSIONS: dict[str, tuple[str, int]] = {
    "status": ("production.gateway.status", 1),
    "submit": ("production.gateway.submit", 2),
    "control": ("production.gateway.control", 2),
    "camera": ("production.gateway.camera", 1),
    "read_own": ("production.jobs.view", 1),
}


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


def _busy_body() -> dict:
    """What an ingress check that found no free database connection answers: the Hub's own word for "try again"."""
    return {"error": "ent_db_unavailable", "reason": "pool_exhausted"}


@dataclass
class ActiveSession:
    """Tracks an active native WSS or streaming session for <=5s revocation closure."""

    session_id: str  # Unique stream or socket identifier.
    principal_id: str  # Bound service_account or user ID.
    endpoint_id: str  # Bound gateway endpoint UUID.
    close_cb: object  # Callable invoked to close the session on revocation.


class SessionRegistry:
    """Revocation-aware registry of active native gateway streams."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._sessions: dict[str, ActiveSession] = {}

    def register(self, session: ActiveSession) -> None:
        with self._lock:
            self._sessions[session.session_id] = session

    def unregister(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def revoke_principal(self, principal_id: str) -> int:
        with self._lock:
            targets = [s for s in self._sessions.values() if s.principal_id == principal_id]
            for s in targets:
                self._sessions.pop(s.session_id, None)
        for s in targets:
            if callable(s.close_cb):
                s.close_cb()
        return len(targets)

    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)


def is_placeholder_api_key(raw_token: str | None) -> bool:
    """Return True for 8-digit numeric preset placeholder passwords (AT-059)."""
    if not raw_token or not isinstance(raw_token, str):
        return False
    tok = raw_token.strip()
    return len(tok) == 8 and tok.isdigit()


def check_origin_header(
    origin: str | None,
    allowed_host: str | None,
    *,
    validated_host: str | None = None,
) -> None:
    """Reject cross-origin browser requests when Origin disagrees with allowed_host or validated Host."""
    if not origin:
        return
    clean = origin.strip().lower()
    if clean == "null":
        raise ParserRejection(403, "origin_rejected")
    for prefix in ("https://", "http://"):
        if clean.startswith(prefix):
            clean = clean[len(prefix):]
            break
    origin_host = clean.split("/", 1)[0].split(":", 1)[0]
    expected_host = (allowed_host or validated_host or "").strip().lower()
    if not expected_host or origin_host != expected_host:
        raise ParserRejection(403, "origin_mismatch")


def check_sni_host_agreement(host_header: str | None, sni_host: str | None, allowed_host: str | None) -> str:
    """Validate Host header, optional TLS SNI, and endpoint allowed_host agreement."""
    host_name = validate_host_header(host_header, allowed_host)
    if sni_host is not None:
        sni_name = validate_host_header(sni_host, allowed_host)
        if sni_name != host_name:
            raise ParserRejection(403, "sni_host_mismatch")
    return host_name


def enforce_client_policy(
    principal: companion_auth.PrincipalProof,
    binding_meta: dict | None,
    *,
    profile_tls_mode: str = "strict_ca",
    rate_limiter: RateLimiter = _RATE_LIMITER,
) -> None:
    """Enforce mTLS requirement and per-binding rate limit without global downgrade (AT-056)."""
    require_mtls = bool((binding_meta or {}).get("require_mtls")) or profile_tls_mode == "strict_mtls"
    if require_mtls and not principal.mtls_verified:
        raise ProtocolError(403, "mtls_required", "mutual TLS client certificate required for this profile")
    if principal.principal_kind == "service_account" and binding_meta:
        limit = int(binding_meta.get("max_requests_per_min", 60))
        if not rate_limiter.check(principal.principal_id, limit):
            raise ProtocolError(429, "rate_limited", "gateway client rate limit exceeded")


def build_gateway_ssl_context(
    *,
    certfile: str,
    keyfile: str,
    cafile: str | None = None,
    tls_mode: str = "strict_ca",
) -> ssl.SSLContext:
    """Build a strict TLS server SSLContext for the dedicated native gateway listener (AT-058)."""
    if tls_mode not in ("strict_ca", "strict_mtls"):
        raise ProtocolError(403, "insecure_tls_mode_rejected", "unverified TLS modes are rejected")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    if cafile:
        ctx.load_verify_locations(cafile=cafile)
    ctx.verify_mode = ssl.CERT_REQUIRED if tls_mode == "strict_mtls" else ssl.CERT_NONE
    return ctx


def build_client_ssl_context(
    *,
    cafile: str | None = None,
    certfile: str | None = None,
    keyfile: str | None = None,
) -> ssl.SSLContext:
    """Build a strict TLS client SSLContext requiring certificate and hostname verification."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    if certfile:
        ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return ctx


def _load_service_account_binding(service_account_id: str) -> dict | None:
    with store.get("service").read.task("production_gateway") as rtx:
        return production_gateway_clients.find_binding_for_service_account(rtx, service_account_id)


def dispatch_native_request(
    *,
    profile_id: str,
    method: str,
    path: str,
    query: str = "",
    body_bytes: bytes = b"",
    headers: dict[str, str] | None = None,
    principal: companion_auth.PrincipalProof | None,
    endpoint_id: str,
    allowed_host: str | None = None,
    sni_host: str | None = None,
    binding_meta: dict | None = None,
    profile_tls_mode: str = "strict_ca",
    adapter_ctx: dict | None = None,
    preserves_admission_context: bool = False,
    native_enabled: bool = True,
    rate_limiter: RateLimiter = _RATE_LIMITER,
    authorize_op_fn=None,
    status_snapshot_fn=None,
) -> tuple[int, dict]:
    """Execute full deny-default ingress checks and dispatch to the protocol adapter."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if is_placeholder_api_key(hdrs.get("x-api-key")) or is_placeholder_api_key(
        hdrs.get("authorization", "").removeprefix("Bearer ").strip()
    ):
        return 401, {"error": "placeholder_credentials_rejected"}
    try:
        host_name = check_sni_host_agreement(hdrs.get("host"), sni_host, allowed_host)
        check_origin_header(hdrs.get("origin"), allowed_host, validated_host=host_name)
        adapter = get_adapter(profile_id, preserves_admission_context=preserves_admission_context)
        parsed = parse_profile_request(
            adapter.spec,
            method,
            path,
            query=query,
            body_bytes=body_bytes,
            headers=hdrs,
        )
    except ParserRejection as exc:
        return exc.status_code, {"error": exc.error_code}
    except ProtocolError as exc:
        return exc.status_code, {"error": exc.error_code}

    if principal is None:
        return 401, {"error": "unauthorized"}

    try:
        enforce_client_policy(
            principal,
            binding_meta,
            profile_tls_mode=profile_tls_mode,
            rate_limiter=rate_limiter,
        )
    except ProtocolError as exc:
        return exc.status_code, {"error": exc.error_code}

    if binding_meta is not None:
        if not binding_meta.get("enabled", True) or binding_meta.get("revoked_at") is not None:
            return 403, {"error": "binding_revoked"}
        allowed_ops = set(binding_meta.get("allowed_operations") or ())
        if parsed.route.operation not in allowed_ops:
            return 403, {"error": "operation_not_allowed"}
        allowed_eps = {str(ep) for ep in (binding_meta.get("allowed_endpoints") or ())}
        if binding_meta.get("client_kind") in ("native_slicer", "gateway_status") and not allowed_eps:
            return 403, {"error": "endpoint_not_allowed"}
        if allowed_eps and endpoint_id not in allowed_eps:
            return 403, {"error": "endpoint_not_allowed"}
        allowed_profiles = set(binding_meta.get("allowed_profiles") or ())
        if allowed_profiles and profile_id not in allowed_profiles:
            return 403, {"error": "profile_not_allowed"}

    if not native_enabled:
        return 403, {"error": "native_disabled"}

    if authorize_op_fn is not None:
        try:
            authorize_op_fn(parsed.route.operation)
        except store.PermissionDenied:
            return 403, {"error": "forbidden"}
        except ProtocolError as exc:
            return exc.status_code, {"error": exc.error_code}
        except store.StoreBusy:
            return 503, _busy_body()
        except (modules.ModuleError, store.StoreError):
            return 503, {"error": "unavailable"}

    # The printer status is read only for a status operation, and only once every check above has passed.
    if status_snapshot_fn is not None and parsed.route.operation == "status" and "snapshot" not in (adapter_ctx or {}):
        try:
            snapshot = status_snapshot_fn()
        except store.StoreBusy:     # not an unavailable printer: ask again
            return 503, _busy_body()
        if snapshot is not None:
            adapter_ctx = {**(adapter_ctx or {}), "snapshot": snapshot}

    try:
        return adapter.handle_request(adapter_ctx or {}, parsed)
    except ProtocolError as exc:
        return exc.status_code, adapter.map_error(exc.error_code, exc.message)


async def handle_submit(request) -> JSONResponse:
    """HTTP handler for POST /api/production/v1/gateway/endpoints/{id}/submit."""
    if not (_capability_enabled("companion_submission") or _capability_enabled("native_slicer")):
        return _reply({"error": "not_found"}, 404)
    principal = companion_auth.proof(request)
    if principal is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        endpoint_id = str(UUID(request.path_params["id"]))
    except (KeyError, ValueError):
        return _reply({"error": "not_found"}, 404)
    try:
        body_bytes = await http_body.read_bytes(request, MAX_JSON_BYTES)
    except http_body.BodyTooLarge:
        return _reply({"error": "payload_too_large"}, 413)
    headers = dict(request.headers)
    if is_placeholder_api_key(headers.get("x-api-key")):
        return _reply({"error": "placeholder_credentials_rejected"}, 401)

    try:
        adapter = get_adapter("orca-sw-agent")
        parsed = parse_profile_request(
            adapter.spec,
            "POST",
            f"/api/production/v1/gateway/endpoints/{endpoint_id}/submit",
            body_bytes=body_bytes,
            headers=headers,
        )
    except ParserRejection as exc:
        return _reply({"error": exc.error_code}, exc.status_code)
    except ProtocolError as exc:
        return _reply({"error": exc.error_code}, exc.status_code)

    try:
        live_epoch = admission_anchor.read()
    except OSError:
        return _reply({"error": "admission_epoch_unavailable"}, 503)

    if principal.principal_kind == "service_account":
        try:
            binding_meta = await run_in_threadpool(_load_service_account_binding, principal.principal_id)
        except store.StoreBusy as exc:
            return service.busy_reply(exc)
        except (modules.ModuleError, store.StoreError):
            return _reply({"error": "unavailable"}, 503)
        if not binding_meta or not binding_meta.get("enabled", True) or binding_meta.get("revoked_at") is not None:
            return _reply({"error": "forbidden"}, 403)
        try:
            enforce_client_policy(principal, binding_meta)
        except ProtocolError as exc:
            return _reply({"error": exc.error_code}, exc.status_code)

    project = str((parsed.json_body or {}).get("project_id") or "")

    def _run_submit(tx, _actor):
        submit_actor = companion_auth.resolve_companion_actor(
            tx,
            action="production.jobs.submit",
            min_level=2,
            op="submit",
            endpoint_id=endpoint_id,
            project=project,
        )
        if submit_actor is None:
            raise store.PermissionDenied("production.jobs.submit denied")
        ep_info = production_gateway_clients.resolve_endpoint_target(tx, endpoint_id)
        if ep_info is None:
            return 404, {"error": "not_found"}
        if not ep_info.get("enabled"):
            return 403, {"error": "forbidden"}
        destination = ep_info.get("target")
        if not destination:
            return 404, {"error": "not_found"}

        def _submit_admitted(*, alias, artifact_id, epoch, context_id, idempotency_key, payload):
            del alias
            return production_gateway_clients.companion_submit(
                tx,
                context_id=context_id,
                live_epoch=live_epoch,
                claimed_epoch=epoch,
                project=project,
                destination=destination,
                key=idempotency_key,
                payload=payload,
            )

        return adapter.handle_request({"submit_admitted": _submit_admitted}, parsed)

    try:
        status, payload = await run_in_threadpool(
            companion_auth.scoped_write_tx,
            principal,
            action="production.gateway.submit",
            min_level=2,
            op="submit",
            endpoint_id=endpoint_id,
            project=project,
            callback=_run_submit,
        )
        return _reply(payload, status)
    except ParserRejection as exc:
        return _reply({"error": exc.error_code}, exc.status_code)
    except ProtocolError as exc:
        return _reply({"error": exc.error_code}, exc.status_code)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except store.ConstraintViolation as exc:
        if exc.constraint == "production_file_cleaned":    # submitted for a file whose bytes were cleaned up
            return _reply({"error": "file_cleaned"}, 409)
        return _reply({"error": "unavailable"}, 503)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)


def _load_native_context(principal: companion_auth.PrincipalProof, endpoint_id: str, profile_id: str) -> dict:
    svc = store.get("service")
    binding_meta = None
    manage_all = False
    if principal.principal_kind == "service_account":
        with svc.read.service_account(principal.token_hash, principal.client_ip, consistency="fresh") as (_tx, sa_row):
            if not sa_row or sa_row.service_account_id != principal.principal_id:
                raise store.PermissionDenied("service account unavailable")
        with store.get("service").read.task("production_gateway") as htx:
            binding_meta = production_gateway_clients.find_binding_for_service_account(htx, principal.principal_id)
        if binding_meta is None:
            raise store.PermissionDenied("gateway client binding missing")
    elif principal.principal_kind == "user":
        with svc.read.user(principal.token_hash, consistency="fresh") as (utx, user_row):
            if not user_row or user_row.user_id != principal.principal_id:
                raise store.PermissionDenied("session unavailable")
            manage_all = production_gateway_clients.has_permission(utx, "production.jobs.manage_all", 2)
    else:
        raise store.PermissionDenied("unsupported principal kind")

    with store.get("service").read.task("production_gateway") as htx:
        qualifications = production_gateway_qualification.list_qualifications(htx) or []
        try:
            ep_ctx = production_gateway_clients.get_native_endpoint_context(htx, endpoint_id, profile_id)
        except store.StoreBusy:     # not an endpoint without a profile
            raise
        except store.StoreError:
            ep_ctx = None

    ep_profile = (ep_ctx or {}).get("endpoint_profile") or {}
    expected_rev = ep_profile.get("profile_revision")
    profile_tls_mode = "strict_ca"
    preserves_admission = False
    matched_qualification = False
    for row in qualifications:
        if (
            row.get("profile_id") == profile_id
            and row.get("status") == "pass"
            and row.get("evidence_level") == "R"
            and (expected_rev is None or row.get("profile_revision") == expected_rev)
        ):
            profile_tls_mode = str(row.get("tls_mode") or "strict_ca")
            preserves_admission = bool(row.get("preserves_admission_context"))
            matched_qualification = True
            break

    return {
        "binding_meta": binding_meta,
        "manage_all": manage_all,
        "ep_ctx": ep_ctx,
        "has_qualifications": bool(qualifications),
        "matched_qualification": matched_qualification,
        "profile_tls_mode": profile_tls_mode,
        "preserves_admission_context": preserves_admission,
    }


async def handle_native(request) -> JSONResponse:
    """HTTP handler for native compatibility listener routes."""
    if not _capability_enabled("native_slicer"):
        return _reply({"error": "not_found"}, 404)
    principal = companion_auth.proof(request)
    if principal is None:
        return _reply({"error": "unauthorized"}, 401)
    profile_id = request.path_params.get("profile_id", "orca-host")
    try:
        endpoint_id = str(UUID(request.path_params.get("id", "")))
    except (KeyError, ValueError, TypeError):
        return _reply({"error": "not_found"}, 404)
    try:
        body_bytes = await http_body.read_bytes(request, MAX_JSON_BYTES)
    except http_body.BodyTooLarge:
        return _reply({"error": "payload_too_large"}, 413)

    try:
        ctx_data = await run_in_threadpool(_load_native_context, principal, endpoint_id, profile_id)
    except store.PermissionDenied:
        return _reply({"error": "forbidden"}, 403)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except (modules.ModuleError, store.StoreError):
        return _reply({"error": "unavailable"}, 503)

    ep_ctx = ctx_data["ep_ctx"]
    if ep_ctx is None:
        return _reply({"error": "not_found"}, 404)
    ep_owner = str(ep_ctx.get("owner_id") or "")
    if principal.principal_kind == "service_account":
        binding_meta = ctx_data["binding_meta"]
        if not binding_meta or str(binding_meta.get("owner_id") or "") != ep_owner:
            return _reply({"error": "forbidden"}, 403)
    elif ep_owner != principal.principal_id and not ctx_data.get("manage_all"):
        return _reply({"error": "forbidden"}, 403)
    if not ep_ctx.get("enabled") or not ep_ctx.get("native_enabled"):
        return _reply({"error": "native_disabled"}, 403)
    ep_profile = ep_ctx.get("endpoint_profile")
    if not isinstance(ep_profile, dict):
        return _reply({"error": "profile_not_bound"}, 403)
    if not ctx_data["matched_qualification"]:
        return _reply({"error": "qualification_required"}, 403)

    def _authorize_op(op: str) -> None:
        action, min_level = _NATIVE_OP_PERMISSIONS.get(op, ("production.gateway.submit", 2))
        companion_auth.scoped_tx(
            principal,
            action=action,
            min_level=min_level,
            op=op,
            endpoint_id=endpoint_id,
            profile=profile_id,
            callback=lambda _tx, _actor: True,
        )

    def _status_snapshot():
        # The status routes answer from the frame the endpoint status route serves this caller, under that route's
        # own check; without it they answer as an unavailable printer (RTA-X0102).
        from .. import gateway_status_api

        return gateway_status_api.native_status_frame(request, UUID(endpoint_id))

    status, payload = await run_in_threadpool(
        dispatch_native_request,
        profile_id=profile_id,
        method=request.method,
        path=request.url.path,
        query=request.url.query,
        body_bytes=body_bytes,
        headers=dict(request.headers),
        principal=principal,
        endpoint_id=endpoint_id,
        allowed_host=ep_ctx.get("allowed_host"),
        binding_meta=ctx_data["binding_meta"],
        profile_tls_mode=ctx_data["profile_tls_mode"],
        adapter_ctx={"endpoint_profile": ep_profile},
        preserves_admission_context=ctx_data["preserves_admission_context"],
        native_enabled=bool(ep_ctx.get("native_enabled")),
        authorize_op_fn=_authorize_op,
        status_snapshot_fn=_status_snapshot,
    )
    reply = _reply(payload, status)
    if payload == _busy_body():
        reply.headers["Retry-After"] = "2"
    return reply
