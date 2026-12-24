"""Authenticated endpoint snapshots and bounded server-sent status events."""
import asyncio
import json
import logging
import time
from typing import NamedTuple
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, StreamingResponse

from ... import modules
from ...api.context import get_ctx
from ...api.middleware import _check_custom_authz, _principal_from_session, _step_up_denied, _verify_enterprise_token
from ...core.hooks import DefaultAuthorizationProvider, get_providers
from ...enterprise import sessions, store
from ...enterprise.store.repos import production_gateway_status
from . import gateway_status, pool_endpoints, service
from .gateway.device_ui import render_device_status_html
from .gateway_status import StatusBroker
from .companion import auth as companion_auth
from .private_api import _proof as _user_proof, _reply


log = logging.getLogger(__name__)  # Report stream closures without endpoint or user identifiers.
BUSY_STREAM_S = 4      # a stream whose right could not be read for this long ends (revocation closes within 5 s)


class _Proof(NamedTuple):
    """The caller's token proof: indexes as (token hash, subject id) like the user-only proof."""

    token_hash: bytes  # SHA-256 digest of the presented token.
    subject: str  # User id, or service account id for a gateway client.
    kind: str = "user"  # Either "user" or "service_account".
    client_ip: str | None = None  # Source address, checked against a service account's allowed networks.


def _proof(request):
    """A user session proof, or the proof of a bound service account (a native slicer or companion agent)."""
    user = _user_proof(request)
    if user is not None:
        return _Proof(user[0], user[1])
    client = companion_auth.proof(request)
    if client is not None and client.principal_kind == "service_account":
        return _Proof(client.token_hash, client.principal_id, "service_account", client.client_ip)
    return None


def _client_principal(proof):
    return companion_auth.PrincipalProof(proof[0], "service_account", proof[1], None, proof.client_ip, False)


def _authorized_client(proof, endpoint):
    """Binding for a service account bound to this endpoint; None when it may not read it."""
    service.require_capability("core", during_drain=True)

    def read(tx, _actor):
        context = production_gateway_status.status_context(tx, endpoint)
        if context is None:
            return None
        return production_gateway_status.binding_from_context(endpoint, context, ("service_account", proof[1]))

    try:
        binding = companion_auth.scoped_tx(_client_principal(proof), action="production.gateway.status", min_level=1,
                                           op="status", endpoint_id=str(endpoint), callback=read)
    except store.PermissionDenied:
        return None
    return None if binding is None else (binding, None, None)


def _active_attempt(proof, endpoint):
    """The endpoint's active attempt as {attempt_id, attempt_revision, state, observation_id, job_id}, or None."""
    def read(tx, _actor=None):
        context = production_gateway_status.status_context(tx, endpoint)
        return context.get("attempt") if context else None

    service.require_capability("core", during_drain=True)
    try:
        if proof.kind == "service_account":
            return companion_auth.scoped_tx(_client_principal(proof), action="production.gateway.status", min_level=1,
                                            op="status", endpoint_id=str(endpoint), callback=read)
        with store.get("service").read.user(proof[0], consistency="fresh") as (tx, row):
            return read(tx) if row and row.user_id == proof[1] and not row.restrictions else None
    except store.PermissionDenied:
        return None


def _authorized(proof, endpoint, path):
    if getattr(proof, "kind", "user") == "service_account":
        return _authorized_client(proof, endpoint)
    service.require_capability("core", during_drain=True)
    pool_data = None
    physical_binding = None
    with store.get("service").read.user(proof[0], consistency="fresh") as (tx, row):
        if not row or row.user_id != proof[1] or row.restrictions:
            return None
        principal = _principal_from_session(sessions.user_row_to_session_dict(row), {})
        scope = (row.role_id, row.policy_version)
        binding = production_gateway_status.resolve(tx, endpoint, scope)
        if binding is not None and binding.reason == "pooled_endpoint" and gateway_status._assignment_enabled():
            pool_data = pool_endpoints.fetch_pool_status(tx, endpoint)
            if not isinstance(pool_data, dict) or pool_data.get("outcome") != "ok":
                return None
            assigned_jobs = pool_data.get("assigned_jobs") or []
            if assigned_jobs:
                job_ep_id = assigned_jobs[0].get("assigned_endpoint_id")
                if job_ep_id:
                    try:
                        physical_binding = production_gateway_status.resolve(tx, UUID(str(job_ep_id)), scope)
                    except ValueError:
                        physical_binding = None
    if binding is None or _step_up_denied(principal, "GET", path) is not None:
        return None
    return (binding, pool_data, physical_binding)


def _frame_snapshot(broker, binding, pool_data, physical_binding):
    if pool_data is not None and getattr(binding, "reason", None) == "pooled_endpoint":
        return broker.snapshot(binding, pool_data=pool_data, physical_binding=physical_binding)
    return broker.snapshot(binding)


def _pool_session_scope(proof, binding):
    return json.dumps([proof[0].hex(), proof[1], getattr(binding, "scope", None)], separators=(",", ":"))


def _frame_cursor(broker, proof, binding, frame, pool_data):
    if pool_data is not None and getattr(binding, "reason", None) == "pooled_endpoint":
        return pool_endpoints.pool_cursor_token(
            broker._secret,
            endpoint_id=str(binding.endpoint),
            endpoint_revision=int(pool_data.get("endpoint_revision") or binding.revision),
            event_epoch=str(pool_data.get("event_epoch") or binding.epoch or ""),
            pool_data=pool_data,
            collector_epoch=str(frame.get("collector_epoch") or ""),
            sequence=int(frame.get("sequence") or 0),
            session_scope=_pool_session_scope(proof, binding),
        )
    return broker.cursor(proof, binding, frame["collector_epoch"], frame["sequence"])


def _validate_cursor(broker, previous, proof, binding, frame, pool_data, last_seq=None):
    if pool_data is not None and getattr(binding, "reason", None) == "pooled_endpoint":
        seq = pool_endpoints.validate_pool_cursor(
            previous,
            broker._secret,
            endpoint_id=str(binding.endpoint),
            endpoint_revision=int(pool_data.get("endpoint_revision") or binding.revision),
            event_epoch=str(pool_data.get("event_epoch") or binding.epoch or ""),
            pool_data=pool_data,
            collector_epoch=str(frame.get("collector_epoch") or ""),
            sequence=int(frame.get("sequence") or 0),
            session_scope=_pool_session_scope(proof, binding),
        )
        if last_seq is not None and int(frame.get("sequence") or 0) < last_seq:
            raise pool_endpoints.PoolCursorResetRequired("snapshot_required")
        return seq
    return broker.position(previous, proof, binding, frame)


def _sse(kind, data, cursor=None):
    event_id = f"id: {cursor}\n" if cursor else ""
    return (event_id + f"event: {kind}\ndata: " + json.dumps(data, separators=(",", ":")) + "\n\n").encode()


async def _events(broker, proof, endpoint, path, binding, previous, raw_token):
    last_seq = None
    checked = time.monotonic()      # when the caller's right to the stream was last read
    while True:
        try:
            if not isinstance(get_providers().authorization, DefaultAuthorizationProvider):
                caller, _, _ = await run_in_threadpool(_verify_enterprise_token, raw_token, touch=False)
                if caller is None or await _check_custom_authz({**caller, "type": caller.get("type") or "user"}, denied_status=403) is not None:
                    return
            auth_res = await run_in_threadpool(_authorized, proof, endpoint, path)
            checked = time.monotonic()
        except store.StoreBusy:     # no connection was free: nothing is sent unchecked, and the next round asks again
            if time.monotonic() - checked >= BUSY_STREAM_S:
                log.warning("Gateway stream ended: the database stayed busy")
                return
            yield b": heartbeat\n\n"
            await asyncio.sleep(1)
            continue
        except (modules.ModuleError, store.StoreError) as exc:
            log.warning("Gateway stream lost authorized storage (%s)", type(exc).__name__)
            return
        if auth_res is None:
            return
        current, pool_data, physical_binding = auth_res
        if current != binding:
            yield _sse("reset", {"reason": "snapshot_required"})
            return
        frame = _frame_snapshot(broker, current, pool_data, physical_binding)
        cursor = _frame_cursor(broker, proof, current, frame, pool_data)
        if previous is None:
            yield _sse("snapshot", frame, cursor)
        else:
            try:
                position = _validate_cursor(broker, previous, proof, current, frame, pool_data, last_seq=last_seq)
            except ValueError:
                yield _sse("reset", {"reason": "snapshot_required"})
                return
            if position < frame["sequence"]:
                yield _sse("delta", frame, cursor)
            else:
                yield b": heartbeat\n\n"
        last_seq = frame["sequence"]
        previous = cursor
        await asyncio.sleep(1)


class _Subscription(StreamingResponse):
    def __init__(self, broker, user, events):
        super().__init__(events, media_type="text/event-stream", headers={
            "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})
        self._broker = broker
        self._user = user

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._broker.release(self._user)


def _broker(request):
    fleet = getattr(get_ctx(request).printers, "production_fleet", None)
    broker = getattr(fleet, "gateway", None)
    if broker is None:
        # A Hub without any configured provider still serves a scoped unknown snapshot.
        if not hasattr(request.app.state, "unavailable_gateway"):
            request.app.state.unavailable_gateway = StatusBroker()
        broker = request.app.state.unavailable_gateway
    return broker


def native_status_frame(request, endpoint):
    """The status frame `GET .../gateway/endpoints/{endpoint}/status` would serve this caller, for the native
    listener's status routes (RTA-X0102); None when that route would not serve it (no proof, not authorized, or the
    store is unavailable), so the native route answers as an unavailable printer. Blocking: call it off the event
    loop."""
    proof = _proof(request)
    if proof is None:
        return None
    path = f"/api/production/v1/gateway/endpoints/{endpoint}/status"
    try:
        auth_res = _authorized(proof, endpoint, path)
    except store.StoreBusy:
        raise
    except (modules.ModuleError, store.StoreError, store.PermissionDenied):
        return None
    if auth_res is None:
        return None
    binding, pool_data, physical_binding = auth_res
    return _frame_snapshot(_broker(request), binding, pool_data, physical_binding)


async def handle(request):
    proof = _proof(request)
    if proof is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        endpoint = UUID(request.path_params["id"])
    except ValueError:
        return _reply({"error": "not_found"}, 404)
    path = request.url.path
    try:
        auth_res = await run_in_threadpool(_authorized, proof, endpoint, path)
    except store.StoreBusy as exc:
        return service.busy_reply(exc)
    except modules.ModuleError:
        return _reply({"error": "unavailable"}, 503)
    if auth_res is None:
        return _reply({"error": "not_found"}, 404)
    if path.endswith("/device"):
        return HTMLResponse(
            render_device_status_html(str(endpoint)),
            headers={
                "Cache-Control": "private, no-store",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
                ),
            },
        )
    binding, pool_data, physical_binding = auth_res
    broker = _broker(request)
    frame = _frame_snapshot(broker, binding, pool_data, physical_binding)
    if path.endswith("/status"):
        if request.query_params:
            return _reply({"error": "invalid_request"}, 422)
        try:    # a second read: the database may have no connection left for it
            attempt = None if pool_data is not None else await run_in_threadpool(_active_attempt, proof, endpoint)
        except store.StoreBusy as exc:
            return service.busy_reply(exc)
        except modules.ModuleError:
            return _reply({"error": "unavailable"}, 503)
        return _reply({**frame, "attempt": attempt, "cursor": _frame_cursor(broker, proof, binding, frame, pool_data)})
    previous = request.headers.get("last-event-id", request.query_params.get("cursor"))
    try:
        if set(request.query_params) - {"cursor"}:
            raise ValueError
        if previous is not None:
            _validate_cursor(broker, previous, proof, binding, frame, pool_data)
    except ValueError:
        return _reply({"error": "snapshot_required"}, 409)
    if request.method == "HEAD":
        return _reply({})
    if not broker.reserve(proof[1]):
        return _reply({"error": "subscription_limit"}, 429)
    return _Subscription(broker, proof[1], _events(broker, proof, endpoint, path, binding, previous, request.state.token))
