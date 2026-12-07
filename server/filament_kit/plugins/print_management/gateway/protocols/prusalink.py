"""Optional PrusaLink v1 vs legacy dialect adapter with strict BGCODE validation (prusa-link)."""
from __future__ import annotations

import hashlib

from .base import (
    ALLOWED_ALIAS_EXTENSIONS,
    ProfileSpec,
    ProtocolAdapter,
    ProtocolError,
    QuarantineReceipt,
    RouteSpec,
    generate_virtual_alias,
    sanitize_display_name,
)

BGCODE_MAGIC = b"GCDE"  # Binary G-code (.bgcode) magic header bytes.

PRUSALINK_ROUTES = (
    RouteSpec("GET", "/api/v1/status", "status", "v1_status"),
    RouteSpec("GET", "/api/v1/job", "status", "v1_job"),
    RouteSpec("PUT", "/api/v1/files/{storage}/{path}", "submit", "v1_upload"),
    RouteSpec("GET", "/api/job", "status", "legacy_job"),
    RouteSpec("POST", "/api/files/local", "submit", "legacy_upload"),
)  # Strict separated v1 and legacy PrusaLink routes.

PRUSALINK_SPEC = ProfileSpec(
    profile_id="prusa-link",
    routes=PRUSALINK_ROUTES,
    preserves_admission_context=False,
    supports_native_status=True,
    supports_camera=False,
)  # Declarative PrusaLink specification.


class PrusaLinkAdapter(ProtocolAdapter):
    """PrusaLink adapter enforcing strict v1 vs legacy dialect separation and BGCODE validation."""

    spec = PRUSALINK_SPEC  # Protocol capability specification.

    def __init__(self, *, dialect: str = "v1") -> None:
        if dialect not in ("v1", "legacy"):
            raise ValueError("PrusaLink dialect must be 'v1' or 'legacy'")
        self.dialect = dialect

    def _enforce_dialect(self, expected_dialect: str, parsed) -> None:
        auth = parsed.headers.get("authorization", "")
        if auth.lower().startswith("digest "):
            raise ProtocolError(401, "unsupported_auth_scheme", "HTTP Digest auth is unsupported; use Bearer/API-Key")
        if self.dialect != expected_dialect:
            raise ProtocolError(422, "dialect_mismatch", "PrusaLink v1/legacy dialect mismatch; no downgrade")

    def _validate_bgcode(self, ext: str, raw_body: bytes) -> None:
        if ext == "bgcode" and not raw_body.startswith(BGCODE_MAGIC):
            raise ProtocolError(415, "invalid_bgcode_format", "invalid BGCODE header; format guessing refused")

    def op_v1_status(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._enforce_dialect("v1", parsed)
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable"}
        temps = snapshot.get("temperatures_c") or {}
        return 200, {
            "printer": {
                "state": (snapshot.get("printer_state") or "IDLE").upper(),
                "temp_nozzle": temps.get("nozzle"),
                "temp_bed": temps.get("bed"),
            }
        }

    def op_v1_job(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._enforce_dialect("v1", parsed)
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable"}
        return 200, {
            "state": (snapshot.get("printer_state") or "IDLE").upper(),
            "progress": snapshot.get("progress_percent"),
            "time_remaining": snapshot.get("eta_seconds"),
        }

    def op_v1_upload(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._enforce_dialect("v1", parsed)
        storage = parsed.path_params.get("storage")
        if storage != "usb":
            raise ProtocolError(422, "unsupported_storage", "only virtual 'usb' storage namespace is supported")
        filename = sanitize_display_name(parsed.path_params.get("path") or "upload.bgcode")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            raise ProtocolError(415, "unsupported_media_type")
        if not parsed.raw_body:
            raise ProtocolError(400, "empty_upload")
        self._validate_bgcode(ext, parsed.raw_body)
        alias = generate_virtual_alias(ext)
        digest = hashlib.sha256(parsed.raw_body).hexdigest()
        upload_fn = ctx.get("store_upload")
        stored = (
            upload_fn(
                alias=alias,
                display_name=filename,
                sha256=digest,
                raw_bytes=parsed.raw_body,
                quarantine_only=True,
                headers=parsed.headers,
            )
            if callable(upload_fn)
            else {"artifact_id": "00000000-0000-0000-0000-000000000000"}
        )
        receipt = QuarantineReceipt(alias=alias, artifact_id=str(stored["artifact_id"]))
        return 201, {"file": alias, **receipt.to_dict()}

    def op_legacy_job(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._enforce_dialect("legacy", parsed)
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable"}
        return 200, {"state": snapshot.get("printer_state") or "Operational", "progress": {"completion": snapshot.get("progress_percent")}}

    def op_legacy_upload(self, ctx: dict, parsed) -> tuple[int, dict]:
        self._enforce_dialect("legacy", parsed)
        filename = sanitize_display_name(parsed.headers.get("x-file-name") or ctx.get("filename") or "upload.gcode")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            raise ProtocolError(415, "unsupported_media_type")
        if not parsed.raw_body:
            raise ProtocolError(400, "empty_upload")
        self._validate_bgcode(ext, parsed.raw_body)
        alias = generate_virtual_alias(ext)
        digest = hashlib.sha256(parsed.raw_body).hexdigest()
        upload_fn = ctx.get("store_upload")
        stored = (
            upload_fn(
                alias=alias,
                display_name=filename,
                sha256=digest,
                raw_bytes=parsed.raw_body,
                quarantine_only=True,
                headers=parsed.headers,
            )
            if callable(upload_fn)
            else {"artifact_id": "00000000-0000-0000-0000-000000000000"}
        )
        receipt = QuarantineReceipt(alias=alias, artifact_id=str(stored["artifact_id"]))
        return 201, {"done": True, "files": {"local": {"name": alias}}, **receipt.to_dict()}
