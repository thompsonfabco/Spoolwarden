"""Candidate Moonraker HTTP and JSON-RPC subset adapter (orca-moonraker)."""
from __future__ import annotations

import hashlib
import re

from .base import (
    ALLOWED_ALIAS_EXTENSIONS,
    AdmittedJobReceipt,
    ProfileSpec,
    ProtocolAdapter,
    ProtocolError,
    QuarantineReceipt,
    RouteSpec,
    generate_virtual_alias,
    is_valid_virtual_alias,
    sanitize_display_name,
)

ALLOWED_OBJECTS = frozenset({
    "print_stats",
    "display_status",
    "virtual_sdcard",
    "extruder",
    "heater_bed",
    "webhooks",
})  # Strictly allowlisted Moonraker status objects.

SDCARD_PRINT_RE = re.compile(
    r'^SDCARD_PRINT_FILE\s+FILENAME="([^"]+)"\s*$'
)  # Single-line typed SDCARD_PRINT_FILE alias pattern.

MOONRAKER_RPC_METHODS = frozenset({
    "server.info",
    "printer.info",
    "printer.objects.list",
    "printer.objects.query",
    "printer.objects.subscribe",
    "printer.print.start",
    "printer.print.pause",
    "printer.print.resume",
    "printer.print.cancel",
    "printer.gcode.script",
})  # Allowlisted JSON-RPC methods (printer.gcode.script is denied unless explicitly qualified).

MOONRAKER_ROUTES = (
    RouteSpec("GET", "/server/info", "status", "server_info"),
    RouteSpec("GET", "/printer/info", "status", "printer_info"),
    RouteSpec("GET", "/printer/objects/list", "status", "objects_list"),
    RouteSpec("POST", "/printer/objects/query", "status", "objects_query", requires_json=True),
    RouteSpec("GET", "/printer/objects/query", "status", "objects_query"),
    RouteSpec("POST", "/server/files/upload", "submit", "file_upload"),
    RouteSpec("GET", "/server/files/list", "read_own", "files_list"),
    RouteSpec("GET", "/server/files/roots", "status", "files_roots"),
    RouteSpec("GET", "/server/files/metadata", "read_own", "file_metadata"),
    RouteSpec("POST", "/printer/print/start", "control", "print_start", requires_json=True),
    RouteSpec("POST", "/printer/print/pause", "control", "print_pause"),
    RouteSpec("POST", "/printer/print/resume", "control", "print_resume"),
    RouteSpec("POST", "/printer/print/cancel", "control", "print_cancel"),
    RouteSpec("POST", "/printer/gcode/script", "control", "gcode_script", requires_json=True),
    RouteSpec("GET", "/server/database/item", "status", "database_item"),
)  # Allowlisted Moonraker HTTP routes.

MOONRAKER_SPEC = ProfileSpec(
    profile_id="orca-moonraker",
    routes=MOONRAKER_ROUTES,
    rpc_methods=MOONRAKER_RPC_METHODS,
    preserves_admission_context=False,
    supports_native_status=True,
    supports_camera=False,
)  # Declarative Moonraker subset specification.


class MoonrakerAdapter(ProtocolAdapter):
    """Moonraker HTTP + WSS JSON-RPC subset with deny-default /printer/gcode/script."""

    spec = MOONRAKER_SPEC  # Protocol specification.

    def __init__(self, *, preserves_admission_context: bool = False) -> None:
        self.spec = ProfileSpec(
            profile_id="orca-moonraker",
            routes=MOONRAKER_ROUTES,
            rpc_methods=MOONRAKER_RPC_METHODS,
            preserves_admission_context=preserves_admission_context,
            supports_native_status=True,
            supports_camera=False,
        )

    def _project_objects(self, snapshot: dict, requested: dict | list | None = None) -> dict:
        if snapshot.get("connection_state") in ("offline", "stale", "unknown", None):
            raise ProtocolError(503, "printer_unavailable")
        temps = snapshot.get("temperatures_c") or {}
        state_map = {
            "printing": "printing",
            "paused": "paused",
            "idle": "standby",
            "complete": "complete",
            "error": "error",
        }
        full = {
            "print_stats": {
                "state": state_map.get(snapshot.get("printer_state") or "", "standby"),
                "filename": None,
            },
            "display_status": {
                "progress": (snapshot["progress_percent"] / 100.0)
                if snapshot.get("progress_percent") is not None
                else None,
            },
            "virtual_sdcard": {
                "progress": (snapshot["progress_percent"] / 100.0)
                if snapshot.get("progress_percent") is not None
                else None,
                "is_active": snapshot.get("printer_state") == "printing",
            },
            "extruder": {"temperature": temps.get("nozzle"), "target": None},
            "heater_bed": {"temperature": temps.get("bed"), "target": None},
            "webhooks": {"state": "ready" if snapshot.get("connection_state") == "connected" else "shutdown"},
        }
        if requested is None:
            return full
        names = list(requested.keys()) if isinstance(requested, dict) else list(requested)
        for name in names:
            if name not in ALLOWED_OBJECTS:
                raise ProtocolError(403, "object_not_allowed", f"Moonraker object {name!r} is denied")
        return {name: full[name] for name in names}

    def op_server_info(self, ctx: dict, parsed) -> tuple[int, dict]:
        del ctx, parsed
        return 200, {"result": {"klippy_state": "ready", "components": ["spoolwarden_gateway"]}}

    def op_printer_info(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        snapshot = ctx.get("snapshot") or {}
        state = "ready" if snapshot.get("connection_state") == "connected" else "offline"
        return 200, {"result": {"state": state, "state_message": state}}

    def op_objects_list(self, ctx: dict, parsed) -> tuple[int, dict]:
        del ctx, parsed
        return 200, {"result": {"objects": sorted(ALLOWED_OBJECTS)}}

    def op_objects_query(self, ctx: dict, parsed) -> tuple[int, dict]:
        body = parsed.json_body or {}
        requested = body.get("objects")
        if requested is not None and not isinstance(requested, dict):
            raise ProtocolError(422, "invalid_objects_query")
        status = self._project_objects(ctx.get("snapshot") or {}, requested)
        return 200, {"result": {"status": status}}

    def op_file_upload(self, ctx: dict, parsed) -> tuple[int, dict]:
        filename = sanitize_display_name(
            parsed.headers.get("x-file-name") or ctx.get("filename") or "upload.gcode"
        )
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_ALIAS_EXTENSIONS:
            raise ProtocolError(415, "unsupported_media_type")
        if not parsed.raw_body:
            raise ProtocolError(400, "empty_upload")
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
            return 201, {"result": {"item": {"path": alias, "root": "gcodes"}, **receipt.to_dict()}}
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
        )
        return 201, {"result": {"item": {"path": alias, "root": "gcodes"}, **receipt.to_dict()}}

    def op_files_list(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        files = ctx.get("virtual_files") or []
        projected = [
            {
                "path": item["alias"],
                "display_name": item.get("display_name"),
                "quarantine_only": bool(item.get("quarantine_only", True)),
            }
            for item in files
        ]
        return 200, {"result": projected}

    def op_files_roots(self, ctx: dict, parsed) -> tuple[int, dict]:
        del ctx, parsed
        return 200, {"result": [{"name": "gcodes", "path": "/virtual/gcodes", "permissions": "rw"}]}

    def op_file_metadata(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        alias = ctx.get("filename") or ""
        if not is_valid_virtual_alias(alias):
            raise ProtocolError(404, "virtual_file_not_found")
        for item in ctx.get("virtual_files") or []:
            if item.get("alias") == alias:
                return 200, {"result": {"filename": alias, "quarantine_only": bool(item.get("quarantine_only", True))}}
        raise ProtocolError(404, "virtual_file_not_found")

    def _dispatch_typed(self, ctx: dict, action: str, payload: dict) -> tuple[int, dict]:
        dispatch_fn = ctx.get("dispatch_command")
        if not callable(dispatch_fn):
            raise ProtocolError(409, "approval_required")
        res = dispatch_fn(action=action, payload=payload)
        if res.get("outcome") == "approval_required":
            raise ProtocolError(409, "approval_required")
        if res.get("outcome") not in ("queued", "ok", "existing"):
            raise ProtocolError(409, res.get("outcome") or "command_rejected")
        return 200, {"result": "ok"}

    def op_print_start(self, ctx: dict, parsed) -> tuple[int, dict]:
        body = parsed.json_body or {}
        alias = body.get("filename")
        if not is_valid_virtual_alias(alias):
            raise ProtocolError(403, "invalid_virtual_alias", "only owned sw-* virtual aliases may be started")
        owned_aliases = set(ctx.get("owned_aliases") or ())
        owned_aliases.update(item.get("alias") for item in (ctx.get("virtual_files") or []) if item.get("alias"))
        if alias not in owned_aliases:
            raise ProtocolError(404, "virtual_file_not_found")
        return self._dispatch_typed(ctx, "start", {"alias": alias})

    def op_print_pause(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        return self._dispatch_typed(ctx, "pause", {})

    def op_print_resume(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        return self._dispatch_typed(ctx, "resume", {})

    def op_print_cancel(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        return self._dispatch_typed(ctx, "cancel", {})

    def op_gcode_script(self, ctx: dict, parsed) -> tuple[int, dict]:
        ep_profile = ctx.get("endpoint_profile") or {}
        if not ep_profile.get("allow_typed_gcode_start"):
            raise ProtocolError(403, "raw_gcode_denied", "/printer/gcode/script is denied")
        body = parsed.json_body or {}
        script = body.get("script")
        if not isinstance(script, str) or "\n" in script or "\r" in script or ";" in script:
            raise ProtocolError(403, "raw_gcode_denied", "multi-line or raw gcode scripts are denied")
        match = SDCARD_PRINT_RE.match(script.strip())
        if not match:
            raise ProtocolError(403, "raw_gcode_denied", "only single typed SDCARD_PRINT_FILE alias is permitted")
        alias = match.group(1)
        if not is_valid_virtual_alias(alias):
            raise ProtocolError(403, "invalid_virtual_alias", "forged or non-virtual alias rejected")
        owned_aliases = {item.get("alias") for item in (ctx.get("virtual_files") or [])}
        if alias not in owned_aliases:
            raise ProtocolError(404, "virtual_file_not_found")
        return self._dispatch_typed(ctx, "start", {"alias": alias})

    def op_database_item(self, ctx: dict, parsed) -> tuple[int, dict]:
        del parsed
        ep_profile = ctx.get("endpoint_profile") or {}
        if not ep_profile.get("allow_database_lane_projection"):
            raise ProtocolError(403, "database_access_denied")
        return 200, {"result": {"namespace": "spoolman_projection", "value": ctx.get("lane_projection") or {}}}

    def handle_rpc(self, ctx: dict, rpc_msg: dict) -> dict:
        """Handle a single validated JSON-RPC 2.0 request."""
        method = rpc_msg["method"]
        params = rpc_msg.get("params") or {}
        req_id = rpc_msg.get("id")
        if method == "printer.gcode.script":
            class _FakeParsed:
                json_body = params
                headers = {}
            _, res = self.op_gcode_script(ctx, _FakeParsed())
            return {"jsonrpc": "2.0", "id": req_id, "result": res.get("result", "ok")}
        if method == "printer.objects.query":
            status = self._project_objects(ctx.get("snapshot") or {}, params.get("objects"))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"status": status}}
        if method == "printer.objects.list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"objects": sorted(ALLOWED_OBJECTS)}}
        if method == "printer.objects.subscribe":
            status = self._project_objects(ctx.get("snapshot") or {}, params.get("objects"))
            return {"jsonrpc": "2.0", "id": req_id, "result": {"status": status}}
        if method == "server.info":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"klippy_state": "ready"}}
        if method == "printer.info":
            _, res = self.op_printer_info(ctx, None)
            return {"jsonrpc": "2.0", "id": req_id, "result": res["result"]}
        if method == "printer.print.start":
            class _FakeParsed:
                json_body = params
                headers = {}
            _, res = self.op_print_start(ctx, _FakeParsed())
            return {"jsonrpc": "2.0", "id": req_id, "result": res.get("result", "ok")}
        action_map = {
            "printer.print.pause": "pause",
            "printer.print.resume": "resume",
            "printer.print.cancel": "cancel",
        }
        if method in action_map:
            _, res = self._dispatch_typed(ctx, action_map[method], params)
            return {"jsonrpc": "2.0", "id": req_id, "result": res.get("result", "ok")}
        raise ProtocolError(403, "rpc_method_denied")
