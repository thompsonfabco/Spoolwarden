"""Canonical Hub HTTPS/WSS endpoint contract for the dedicated Spoolwarden Orca agent (orca-sw-agent)."""
from __future__ import annotations

import hashlib

from .base import (
    ALLOWED_ALIAS_EXTENSIONS,
    AdmittedJobReceipt,
    ProfileSpec,
    ProtocolAdapter,
    ProtocolError,
    QuarantineReceipt,
    RouteSpec,
    generate_virtual_alias,
    sanitize_display_name,
)

ORCA_AGENT_ROUTES = (
    RouteSpec("GET", "/api/production/v1/gateway/endpoints", "status", "list_endpoints"),
    RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/status", "status", "endpoint_status"),
    RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/verify_job", "submit", "verify_job", requires_json=True),
    RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/submit", "submit", "submit_job", requires_json=True),
    RouteSpec("POST", "/api/production/v1/gateway/endpoints/{id}/commands", "control", "send_command", requires_json=True),
    RouteSpec("GET", "/api/production/v1/gateway/endpoints/{id}/camera", "camera", "camera_stream"),
)  # Canonical Hub routes for the dedicated Spoolwarden Orca agent.

ORCA_AGENT_SPEC = ProfileSpec(
    profile_id="orca-sw-agent",
    routes=ORCA_AGENT_ROUTES,
    rpc_methods=frozenset({"status.subscribe", "status.snapshot"}),
    preserves_admission_context=True,
    supports_native_status=True,
    supports_camera=True,
)  # Declarative specification for orca-sw-agent.


class OrcaAgentAdapter(ProtocolAdapter):
    """Canonical Hub adapter for the dedicated Spoolwarden Orca agent."""

    spec = ORCA_AGENT_SPEC  # Protocol capability specification.

    def op_list_endpoints(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        return 200, {"endpoints": ctx.get("endpoints") or []}

    def op_endpoint_status(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable", "connection_state": snapshot.get("connection_state") or "unknown"}
        return 200, dict(snapshot)

    def op_verify_job(self, ctx: dict, parsed) -> tuple[int, dict]:
        """No-op job eligibility probe: never creates artifacts, jobs, or plates."""
        del ctx
        body = parsed.json_body or {}
        filename = sanitize_display_name(body.get("filename") or "probe.3mf")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            return 200, {"eligible": False, "reason": "unsupported_extension"}
        return 200, {
            "eligible": True,
            "probe_only": True,
            "artifact_created": False,
            "job_created": False,
        }

    def op_submit_job(self, ctx: dict, parsed) -> tuple[int, dict]:
        body = parsed.json_body or {}
        filename = sanitize_display_name(body.get("filename") or "job.3mf")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            raise ProtocolError(415, "unsupported_media_type")
        alias = generate_virtual_alias(ext)
        epoch = body.get("admission_epoch") or parsed.headers.get("x-spoolwarden-epoch")
        context_id = body.get("admission_context_id") or parsed.headers.get("x-spoolwarden-context")
        idempotency_key = body.get("idempotency_key") or parsed.headers.get("x-spoolwarden-key")
        artifact_id = body.get("artifact_id")
        if not (epoch and context_id and idempotency_key and artifact_id):
            receipt = QuarantineReceipt(
                alias=alias,
                artifact_id=str(artifact_id or hashlib.sha256(alias.encode()).hexdigest()[:32]),
            )
            return 202, receipt.to_dict()
        submit_fn = ctx.get("submit_admitted")
        if not callable(submit_fn):
            raise ProtocolError(503, "admission_unavailable")
        sub = submit_fn(
            alias=alias,
            artifact_id=str(artifact_id),
            epoch=str(epoch),
            context_id=str(context_id),
            idempotency_key=str(idempotency_key),
            payload=body,
        )
        if sub.get("outcome") in ("submission_reconciliation_required", "conflict"):
            raise ProtocolError(409, sub["outcome"])
        if sub.get("outcome") not in ("created", "existing"):
            raise ProtocolError(422, sub.get("outcome") or "submission_rejected")
        receipt = AdmittedJobReceipt(
            alias=alias,
            job_id=str(sub["job_id"]),
            receipt_id=str(sub["receipt_id"]),
            state=str(sub.get("state") or "held"),
            approval_required=True,
        )
        return 201, receipt.to_dict()

    def op_send_command(self, ctx: dict, parsed) -> tuple[int, dict]:
        body = parsed.json_body or {}
        action = body.get("action")
        if action not in ("start", "pause", "resume", "cancel"):
            raise ProtocolError(422, "unsupported_command")
        dispatch_fn = ctx.get("dispatch_command")
        if not callable(dispatch_fn):
            raise ProtocolError(409, "approval_required")
        res = dispatch_fn(action=action, payload=body)
        if res.get("outcome") == "approval_required":
            raise ProtocolError(409, "approval_required")
        if res.get("outcome") not in ("queued", "ok", "existing"):
            raise ProtocolError(409, res.get("outcome") or "command_rejected")
        return 202, {"outcome": res["outcome"], "action": action}

    def op_camera_stream(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        ticket_fn = ctx.get("issue_camera_ticket")
        if not callable(ticket_fn):
            raise ProtocolError(503, "camera_unavailable")
        return 200, ticket_fn()
