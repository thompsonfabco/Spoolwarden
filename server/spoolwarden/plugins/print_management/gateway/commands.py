"""Canonical gateway command ingress translating typed controls to production_dispatch."""
from __future__ import annotations

from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .... import http_body, modules
from ....enterprise import store
from ....enterprise.store.repos import production_gateway_clients
from .. import admission_anchor, service
from ..companion import auth as companion_auth
from .listener import enforce_client_policy
from .parser import ParserRejection, parse_json_strict
from .protocols.base import ProtocolError

ALLOWED_ACTIONS = frozenset({"start", "pause", "resume", "cancel"})  # Typed control actions permitted.
FORBIDDEN_COMMAND_KEYS = frozenset({
    "gcode",
    "script",
    "raw_gcode",
    "command_line",
    "macro",
    "heater",
    "motion",
    "temperature",
})  # Raw G-code / heater / motion fields unconditionally rejected.
ALLOWED_BODY_KEYS = frozenset({
    "action",
    "attempt_id",
    "attempt_revision",
    "operation_key",
    "readiness_id",
    "observation_id",
    "confirm_intervention",
    "circuit_id",
    "circuit_revision",
    "config_revision",
})  # Allowlisted JSON fields on POST /gateway/endpoints/{id}/commands.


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


def _optional_uuid(body: dict, field: str) -> str | None:
    val = body.get(field)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ParserRejection(422, "invalid_request")
    try:
        return str(UUID(val))
    except (ValueError, TypeError) as exc:
        raise ParserRejection(422, "invalid_request") from exc


def _optional_bool(body: dict, field: str) -> bool:
    val = body.get(field, False)
    if type(val) is not bool:
        raise ParserRejection(422, "invalid_request")
    return val


def _optional_revision(body: dict, field: str) -> int | None:
    val = body.get(field)
    if val is None:
        return None
    if type(val) is not int or not (1 <= val <= 2**63 - 1):
        raise ParserRejection(422, "invalid_request")
    return val


def validate_command_payload(body: dict) -> dict:
    """Validate and normalize a typed gateway command payload; reject raw G-code/motion."""
    if not isinstance(body, dict):
        raise ParserRejection(422, "invalid_request")
    for key in body:
        if key in FORBIDDEN_COMMAND_KEYS:
            raise ParserRejection(403, "raw_gcode_denied", f"forbidden field: {key}")
    if set(body) - ALLOWED_BODY_KEYS:
        raise ParserRejection(422, "unknown_fields")
    action = body.get("action")
    if action not in ALLOWED_ACTIONS:
        raise ParserRejection(422, "unsupported_command")
    try:
        attempt_id = str(UUID(str(body["attempt_id"])))
        operation_key = str(UUID(str(body["operation_key"])))
    except (KeyError, ValueError, TypeError) as exc:
        raise ParserRejection(422, "invalid_command_identifiers") from exc
    attempt_rev = body.get("attempt_revision")
    if type(attempt_rev) is not int or attempt_rev < 1:
        raise ParserRejection(422, "invalid_attempt_revision")
    # The send admission rejects every resume whose command names no circuit (with its revision), so one queued
    # without it could never run: refuse it here instead of answering 202 (RTA-X0026).
    if action == "resume" and (body.get("circuit_id") is None or body.get("circuit_revision") is None):
        raise ParserRejection(422, "circuit_required")
    return {
        "action": action,
        "attempt_id": attempt_id,
        "attempt_revision": attempt_rev,
        "operation_key": operation_key,
        "readiness_id": _optional_uuid(body, "readiness_id"),
        "observation_id": _optional_uuid(body, "observation_id"),
        "confirm_intervention": _optional_bool(body, "confirm_intervention"),
        "circuit_id": _optional_uuid(body, "circuit_id"),
        "circuit_revision": _optional_revision(body, "circuit_revision"),
        "config_revision": _optional_revision(body, "config_revision"),
    }


def dispatch_gateway_command(
    principal: companion_auth.PrincipalProof,
    endpoint_id: str,
    cmd: dict,
    *,
    enqueue_fn=None,
    epoch_fn=None,
    binding_meta: dict | None = None,
) -> tuple[int, dict]:
    """Enforce action-specific permissions, mTLS/rate-limit, and enqueue via gateway_enqueue_command."""
    action = cmd["action"]
    exec_perm = "production.execution.start" if action in ("start", "resume") else "production.execution.pause_cancel"
    if principal.principal_kind == "service_account":
        meta = binding_meta
        if meta is None:
            try:
                with store.get("service").read.task("production_gateway") as rtx:
                    meta = production_gateway_clients.find_binding_for_service_account(rtx, principal.principal_id)
            except store.StoreBusy as exc:
                return 503, {"error": "ent_db_unavailable", "reason": exc.reason}
            except (modules.ModuleError, store.StoreError):
                return 503, {"error": "unavailable"}
        if not meta or not meta.get("enabled", True) or meta.get("revoked_at") is not None:
            return 403, {"error": "forbidden"}
        try:
            enforce_client_policy(principal, meta)
        except ProtocolError as exc:
            return exc.status_code, {"error": exc.error_code}

    read_epoch = epoch_fn or admission_anchor.read
    try:
        epoch = read_epoch()
    except OSError:
        return 503, {"error": "admission_epoch_unavailable"}

    def _run(tx, _actor):
        # Verify action-specific execution permission as well as gateway.control.
        exec_actor = companion_auth.resolve_companion_actor(
            tx,
            action=exec_perm,
            min_level=2,
            op="control",
            endpoint_id=endpoint_id,
        )
        if exec_actor is None:
            return {"outcome": "forbidden"}
        if enqueue_fn is not None:
            return enqueue_fn(
                tx,
                cmd["attempt_id"],
                action,
                cmd["attempt_revision"],
                cmd["operation_key"],
                epoch,
                readiness_id=cmd["readiness_id"],
                observation_id=cmd["observation_id"],
                confirm_intervention=cmd["confirm_intervention"],
                circuit_id=cmd["circuit_id"],
                circuit_revision=cmd["circuit_revision"],
                config_revision=cmd["config_revision"],
            )
        return production_gateway_clients.gateway_enqueue_command(
            tx,
            endpoint_id=endpoint_id,
            attempt_id=cmd["attempt_id"],
            action=action,
            attempt_revision=cmd["attempt_revision"],
            operation_key=cmd["operation_key"],
            epoch=epoch,
            readiness_id=cmd["readiness_id"],
            circuit_id=cmd["circuit_id"],
            circuit_revision=cmd["circuit_revision"],
            config_revision=cmd["config_revision"],
            observation_id=cmd["observation_id"],
            confirm_intervention=cmd["confirm_intervention"],
        )

    try:
        res = companion_auth.scoped_write_tx(
            principal,
            action="production.gateway.control",
            min_level=2,
            op="control",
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
    if outcome in ("forbidden", "denied"):
        return 403, {"error": outcome}
    if outcome == "not_found":
        return 404, {"error": "not_found"}
    if outcome in ("queued", "ok", "existing"):
        return 202, res
    if outcome in ("approval_required", "held", "conflict", "precondition_failed"):
        return 409, {"error": outcome, **{k: v for k, v in res.items() if k != "outcome"}}
    reason = res.get("reason_code")
    return 422, {"error": outcome or "command_rejected", **({"reason_code": reason} if reason else {})}


async def handle(request) -> JSONResponse:
    """HTTP handler for POST /api/production/v1/gateway/endpoints/{id}/commands."""
    if not _capability_enabled("native_slicer"):
        return _reply({"error": "not_found"}, 404)
    principal = companion_auth.proof(request)
    if principal is None:
        return _reply({"error": "unauthorized"}, 401)
    try:
        endpoint_id = str(UUID(request.path_params["id"]))
    except (KeyError, ValueError):
        return _reply({"error": "not_found"}, 404)
    try:
        raw = await http_body.read_bytes(request, 131072)
        body = parse_json_strict(raw)
        cmd = validate_command_payload(body)
    except http_body.BodyTooLarge:
        return _reply({"error": "payload_too_large"}, 413)
    except ParserRejection as exc:
        return _reply({"error": exc.error_code}, exc.status_code)
    except http_body.BadBody:
        return _reply({"error": "invalid_request"}, 422)

    status, payload = await run_in_threadpool(dispatch_gateway_command, principal, endpoint_id, cmd)
    return _reply(payload, status)
