"""Optional Cura OctoPrint Connection profile adapter (cura-octo)."""
from __future__ import annotations

from .base import ProfileSpec, ProtocolError, RouteSpec
from .print_host import PRINT_HOST_ROUTES, PrintHostAdapter

CURA_ROUTES = PRINT_HOST_ROUTES + (
    RouteSpec("GET", "/sockjs/*", "status", "sockjs_status", gated_flag="allow_status"),
)  # Cura OctoPrint Connection routes including optional gated SockJS status.

CURA_SPEC = ProfileSpec(
    profile_id="cura-octo",
    routes=CURA_ROUTES,
    preserves_admission_context=False,
    supports_native_status=True,
    supports_camera=True,
)  # Declarative Cura OctoPrint Connection specification.


class CuraAdapter(PrintHostAdapter):
    """Cura OctoPrint Connection adapter with independent Monitor/upload/camera flags."""

    spec = CURA_SPEC  # Protocol capability specification.

    def __init__(self, *, preserves_admission_context: bool = False) -> None:
        super().__init__(profile_id="cura-octo", preserves_admission_context=preserves_admission_context)
        self.spec = ProfileSpec(
            profile_id="cura-octo",
            routes=CURA_ROUTES,
            preserves_admission_context=preserves_admission_context,
            supports_native_status=True,
            supports_camera=True,
        )

    def op_sockjs_status(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        ep_profile = ctx.get("endpoint_profile") or {}
        if not ep_profile.get("allow_status"):
            raise ProtocolError(403, "status_disabled")
        snapshot = ctx.get("snapshot") or {}
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            return 503, {"error": "printer_unavailable", "state": "Offline"}
        return 200, {
            "current": {
                "state": {"text": snapshot.get("printer_state") or "Operational"},
                "progress": {"completion": snapshot.get("progress_percent")},
                "temps": [snapshot.get("temperatures_c") or {}],
            }
        }
