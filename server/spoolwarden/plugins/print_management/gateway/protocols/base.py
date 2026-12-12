"""Typed protocol adapter port, virtual file aliases, and receipt models for Stage 3 gateway."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import secrets

ALLOWED_ALIAS_EXTENSIONS = frozenset({"gcode", "bgcode", "3mf"})  # Supported printable artifact extensions.
VIRTUAL_ALIAS_RE = re.compile(r"^sw-[0-9a-f]{32}\.[a-z0-9]+$")  # Opaque virtual alias format without |.
DEFAULT_VIRTUAL_TTL_S = 86400  # Default 24-hour lifetime for virtual file aliases.


@dataclass(frozen=True)
class VirtualFileAlias:
    """Scoped opaque virtual file alias never exposing physical SD or raw user filenames."""

    alias: str  # Opaque alias matching sw-<32hex>.<ext>.
    endpoint_id: str  # Owning gateway endpoint UUID.
    owner_id: str  # Owning user ID.
    artifact_id: str  # Uploaded artifact UUID.
    reference_id: str  # Artifact reference UUID.
    quarantine_only: bool  # True when client lacked epoch-bound admission context.
    origin_epoch: str  # Admission epoch at upload time.
    display_name: str  # Sanitized display label.
    expires_at: str  # ISO-8601 UTC expiration timestamp.


@dataclass(frozen=True)
class QuarantineReceipt:
    """Receipt returned for uploads without epoch-bound admission context."""

    alias: str  # Opaque virtual alias for the quarantined artifact.
    artifact_id: str  # Stored artifact UUID.
    quarantine_only: bool = True  # Always True for quarantined uploads.
    outcome: str = "quarantined"  # Stable outcome identifier.
    reason: str = "admission_context_missing"  # Why the upload was quarantined rather than admitted.

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "alias": self.alias,
            "artifact_id": self.artifact_id,
            "quarantine_only": self.quarantine_only,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AdmittedJobReceipt:
    """Receipt returned when an upload or submit carries valid epoch-bound admission context."""

    alias: str  # Opaque virtual alias for the admitted job artifact.
    job_id: str  # Created or existing production job UUID.
    receipt_id: str  # Durable idempotency receipt UUID.
    state: str  # Resulting job state (e.g. awaiting_approval or held).
    approval_required: bool = True  # Native uploads never bypass Hub approval.
    outcome: str = "admitted"  # Stable outcome identifier.

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "alias": self.alias,
            "job_id": self.job_id,
            "receipt_id": self.receipt_id,
            "state": self.state,
            "approval_required": self.approval_required,
        }


@dataclass(frozen=True)
class RouteSpec:
    """One allowlisted HTTP route for a native compatibility profile."""

    method: str  # Uppercase HTTP method (GET, POST, PUT).
    path_pattern: str  # Exact path or prefix ending with /* or template segments.
    operation: str  # Required gateway_client_binding operation (status, submit, control, camera, read_own).
    handler_name: str  # Adapter method name invoked after parser + auth checks.
    requires_json: bool = False  # True if request body must be strict JSON object.
    gated_flag: str | None = None  # Optional endpoint_profile flag that must be True.


@dataclass(frozen=True)
class ProfileSpec:
    """Declarative deny-default capability and route specification for a protocol profile."""

    profile_id: str  # Canonical profile_id from gateway_protocol_profile.
    routes: tuple[RouteSpec, ...]  # Allowlisted HTTP routes.
    rpc_methods: frozenset[str] = frozenset()  # Allowlisted JSON-RPC methods for WSS/RPC.
    preserves_admission_context: bool = False  # False forces quarantine-only uploads.
    supports_native_status: bool = True  # Whether native status endpoints are supported.
    supports_camera: bool = False  # Whether camera relay is supported by this profile.


class ProtocolError(Exception):
    """Protocol-level error mapped to a sanitized HTTP/RPC error envelope."""

    def __init__(self, status_code: int, error_code: str, message: str = "") -> None:
        super().__init__(message or error_code)
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.message = str(message or error_code)


def generate_virtual_alias(ext: str) -> str:
    """Generate a new opaque virtual file alias `sw-<32hex>.<ext>`."""
    clean_ext = str(ext or "").lower().lstrip(".")
    if clean_ext not in ALLOWED_ALIAS_EXTENSIONS:
        raise ProtocolError(415, "unsupported_media_type", "unsupported printable file extension")
    return f"sw-{secrets.token_hex(16)}.{clean_ext}"


def is_valid_virtual_alias(alias: str) -> bool:
    """Return True if alias matches `sw-<32hex>.<ext>` with an allowed extension."""
    if not isinstance(alias, str) or not VIRTUAL_ALIAS_RE.match(alias):
        return False
    ext = alias.rsplit(".", 1)[-1]
    return ext in ALLOWED_ALIAS_EXTENSIONS


def sanitize_display_name(name: str) -> str:
    """Strip directory components and control characters from an uploaded filename."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in base if ord(ch) >= 0x20 and ch not in ("/", "\\"))
    cleaned = cleaned.strip()
    if not cleaned:
        return "untitled.gcode"
    return cleaned[:120]


def store_upload(ctx: dict, **upload) -> dict:
    """Store a native upload through the Hub's upload store and return its artifact reference.

    Without a store (or an already stored artifact) the upload is refused: answering 201 with a made-up
    artifact would tell the slicer its file was kept while the bytes were dropped.
    """
    upload_fn = ctx.get("store_upload")
    if callable(upload_fn):
        return upload_fn(**upload)
    if ctx.get("artifact_id"):
        return {"artifact_id": ctx["artifact_id"]}
    raise ProtocolError(503, "upload_unavailable", "the gateway cannot store uploads here")


class ProtocolAdapter:
    """Base class for native protocol adapters."""

    spec: ProfileSpec = ProfileSpec(profile_id="other-host", routes=())  # Overridden by subclasses.

    def handle_request(self, ctx: dict, parsed) -> tuple[int, dict]:
        """Dispatch a parsed, authorized request to the adapter handler."""
        gated_flag = getattr(parsed.route, "gated_flag", None)
        if gated_flag:
            ep_profile = (ctx or {}).get("endpoint_profile") or {}
            if not ep_profile.get(gated_flag):
                raise ProtocolError(403, "route_disabled", f"{gated_flag} is disabled for this endpoint")
        handler = getattr(self, f"op_{parsed.route.handler_name}", None)
        if handler is None:
            raise ProtocolError(404, "not_found")
        return handler(ctx, parsed)

    def map_status(self, snapshot: dict) -> dict:
        """Map a normalized StatusBroker snapshot into the protocol's status format."""
        return dict(snapshot)

    def map_error(self, error_code: str, detail: str = "") -> dict:
        """Return a sanitized protocol error payload without backend leaks."""
        return {"error": error_code, "message": detail or error_code}
