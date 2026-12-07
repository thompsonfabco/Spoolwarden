"""Shared OctoPrint-compatible HTTP upload and status subset (orca-host, prusa-octo, cura-octo)."""
from __future__ import annotations

import hashlib
import json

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

SUPPORTED_CLIENT_VERSIONS = frozenset({"2.5.2", "2.4.0", "2.8.0", "5.7.0", "1.0"})  # Qualified client version tags.

PRINT_HOST_ROUTES = (
    RouteSpec("GET", "/api/version", "status", "version"),
    RouteSpec("GET", "/api/job", "status", "job"),
    RouteSpec("GET", "/api/printer", "status", "printer"),
    RouteSpec("POST", "/api/files/local", "submit", "upload_local"),
    RouteSpec("POST", "/api/job", "control", "job_command", requires_json=True),
    RouteSpec("GET", "/api/settings", "status", "settings", gated_flag="allow_status"),
    RouteSpec("GET", "/api/connection", "status", "connection", gated_flag="allow_status"),
    RouteSpec("POST", "/api/login", "status", "login", requires_json=True, gated_flag="allow_status"),
)  # Allowlisted OctoPrint-compatible routes.

PRINT_HOST_SPEC = ProfileSpec(
    profile_id="orca-host",
    routes=PRINT_HOST_ROUTES,
    preserves_admission_context=False,
    supports_native_status=True,
    supports_camera=False,
)  # Default declarative spec for OctoPrint-compatible hosts.


class PrintHostAdapter(ProtocolAdapter):
    """OctoPrint HTTP subset adapter enforcing quarantine-only uploads and approval gates."""

    spec = PRINT_HOST_SPEC  # Protocol capability specification.

    def __init__(self, profile_id: str = "orca-host", *, preserves_admission_context: bool = False) -> None:
        self.spec = ProfileSpec(
            profile_id=profile_id,
            routes=PRINT_HOST_ROUTES,
            preserves_admission_context=preserves_admission_context,
            supports_native_status=True,
            supports_camera=False,
        )

    def _check_client_version(self, parsed) -> None:
        version_hdr = parsed.headers.get("x-slicer-version")
        if version_hdr is not None and version_hdr.strip() not in SUPPORTED_CLIENT_VERSIONS:
            raise ProtocolError(422, "unsupported_client_version", "slicer version is not qualified")

    def op_version(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._check_client_version(parsed)
        return 200, {
            "api": "0.1",
            "server": "1.9.0",
            "text": "Spoolwarden Gateway (OctoPrint subset)",
            "profile_id": self.spec.profile_id,
        }

    def op_job(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._check_client_version(parsed)
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable", "state": "Offline"}
        return 200, {
            "state": "Printing" if snapshot.get("printer_state") == "printing" else "Operational",
            "progress": {
                "completion": snapshot.get("progress_percent"),
                "printTimeLeft": snapshot.get("eta_seconds"),
            },
            "job": {"file": {"name": None}},
        }

    def op_printer(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._check_client_version(parsed)
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable", "state": "Offline"}
        temps = snapshot.get("temperatures_c") or {}
        return 200, {
            "temperature": {
                "tool0": {"actual": temps.get("nozzle"), "target": None},
                "bed": {"actual": temps.get("bed"), "target": None},
                "chamber": {"actual": temps.get("chamber"), "target": None},
            },
            "state": {
                "text": snapshot.get("printer_state") or "unknown",
                "flags": {
                    "operational": snapshot.get("connection_state") == "connected",
                    "printing": snapshot.get("printer_state") == "printing",
                    "paused": snapshot.get("printer_state") == "paused",
                },
            },
        }

    def op_upload_local(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._check_client_version(parsed)
        filename = sanitize_display_name(
            parsed.headers.get("x-file-name") or ctx.get("filename") or "upload.gcode"
        )
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            raise ProtocolError(415, "unsupported_media_type", "unsupported printable extension")
        if not parsed.raw_body:
            raise ProtocolError(400, "empty_upload", "upload body must not be empty")

        alias = generate_virtual_alias(ext)
        digest = hashlib.sha256(parsed.raw_body).hexdigest()
        has_provenance = (
            self.spec.preserves_admission_context
            and bool(parsed.headers.get("x-spoolwarden-epoch"))
            and bool(parsed.headers.get("x-spoolwarden-context"))
            and bool(parsed.headers.get("x-spoolwarden-key"))
        )

        upload_fn = ctx.get("store_upload")
        if callable(upload_fn):
            stored = upload_fn(
                alias=alias,
                display_name=filename,
                sha256=digest,
                raw_bytes=parsed.raw_body,
                quarantine_only=not has_provenance,
                headers=parsed.headers,
            )
        else:
            stored = {"artifact_id": ctx.get("artifact_id") or "00000000-0000-0000-0000-000000000000"}

        if not has_provenance:
            receipt = QuarantineReceipt(alias=alias, artifact_id=str(stored["artifact_id"]))
            return 201, {
                "done": True,
                "files": {"local": {"name": alias, "origin": "local"}},
                **receipt.to_dict(),
            }

        submit_fn = ctx.get("submit_admitted")
        if not callable(submit_fn):
            raise ProtocolError(503, "admission_unavailable")
        sub = submit_fn(
            alias=alias,
            artifact_id=str(stored["artifact_id"]),
            epoch=parsed.headers["x-spoolwarden-epoch"],
            context_id=parsed.headers["x-spoolwarden-context"],
            idempotency_key=parsed.headers["x-spoolwarden-key"],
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
        return 201, {
            "done": True,
            "files": {"local": {"name": alias, "origin": "local"}},
            **receipt.to_dict(),
        }

    def op_job_command(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._check_client_version(parsed)
        body = parsed.json_body or {}
        cmd = body.get("command")
        if cmd not in ("start", "pause", "resume", "cancel"):
            raise ProtocolError(422, "unsupported_command", "only typed start/pause/resume/cancel are allowed")
        if cmd == "pause":
            action = body.get("action")
            if action == "resume":
                cmd = "resume"
        dispatch_fn = ctx.get("dispatch_command")
        if not callable(dispatch_fn):
            raise ProtocolError(409, "approval_required", "job requires Hub approval before execution")
        res = dispatch_fn(action=cmd, payload=body)
        if res.get("outcome") == "approval_required":
            raise ProtocolError(409, "approval_required", "job requires Hub approval before execution")
        if res.get("outcome") not in ("queued", "ok", "existing"):
            raise ProtocolError(409, res.get("outcome") or "command_rejected")
        return 204, {}

    def op_settings(self, ctx: dict, parsed) -> tuple[int, dict]:
        del ctx, parsed
        return 200, {"api": {"allowCrossOrigin": False}, "webcam": {"streamUrl": None}}

    def op_connection(self, ctx: dict, parsed) -> tuple[int, dict]:
        snapshot = ctx.get("snapshot") or {}
        return 200, {"current": {"state": snapshot.get("connection_state") or "unknown"}}

    def op_login(self, ctx: dict, parsed) -> tuple[int, dict]:
        del ctx, parsed
        return 200, {"name": "spoolwarden-gateway", "active": True}
