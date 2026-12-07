"""Klipper's narrowly typed attempt port; live authorization is closed until the dispatch gates qualify."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import re
import secrets
from urllib import error, request
from uuid import UUID

from ... import demo
from ...bridge import connection, ftps, tlspin
from ...bridge.klipper import moonraker
from . import service


_MAX_BYTES = 512 * 1024 * 1024  # Maximum immutable artifact accepted by the upload store.
_CHUNK = 64 * 1024  # Memory bound for streaming staged bytes and verifying the remote copy.
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")  # Canonical stored digest representation.
_BAMBU_GCODE_PARAM = "Metadata/plate_1.gcode"  # Default sliced plate path inside a .gcode.3mf package.
_BAMBU_IDLE_STATES = frozenset({"standby", "complete", "cancelled"})  # Normalized Bambu states safe for stage/start.
# Mapping from raw Bambu gcode_state to normalized dispatch states.
_BAMBU_STATE_MAP = {
    "IDLE": "standby",
    "FINISH": "complete",
    "FAILED": "cancelled",
    "RUNNING": "printing",
    "PREPARE": "printing",
    "PAUSE": "paused",
}


class DispatchHeld(RuntimeError):
    """The current evidence cannot authorize the requested operation."""


class UncertainReceipt(RuntimeError):
    """A write may have reached the device. Reconcile before issuing another command."""


class PreSendAborted(DispatchHeld):
    """A pre-socket safety check aborted the command before any transport write."""


@dataclass(frozen=True)
class DispatchReview:
    """Trusted approval/claim projection. Clients cannot supply this through the dispatcher."""
    artifact_digest: str  # Digest of the immutable executable approved for this attempt.
    byte_count: int  # Exact size committed alongside the immutable artifact.
    configuration_digest: str  # SHA256 of the independently reviewed effective configuration evidence.
    configuration_revision: int  # Current qualification revision, checked by the durable authority.


def _authorize_dispatch(printer_id, attempt_id, operation):
    # PM-206/212 must grant a single-use durable send claim, matching approval, profile, epochs and qualification.
    # Until that authority exists, even a configured Klipper with a registered provider remains read-only.
    raise DispatchHeld("physical execution is unqualified")


def _filename(attempt_id, review):
    if (not isinstance(attempt_id, UUID) or not _SHA256.fullmatch(review.artifact_digest)
            or not _SHA256.fullmatch(review.configuration_digest) or type(review.configuration_revision) is not int
            or review.configuration_revision < 1 or type(review.byte_count) is not int
            or not 0 < review.byte_count <= _MAX_BYTES):
        raise DispatchHeld("incomplete qualification evidence")
    return f"sw-{attempt_id.hex}-{review.artifact_digest}.gcode"


def _digest(stream, size):
    digest = hashlib.sha256()
    count = 0
    while block := stream.read(_CHUNK):
        count += len(block)
        if count > size:
            raise DispatchHeld("staged content length differs")
        digest.update(block)
    if count != size:
        raise DispatchHeld("staged content length differs")
    return digest.hexdigest()


def _record_configuration(printer_id, attempt_id, observed):
    from ...enterprise import store
    from ...enterprise.store.repos import production_control

    # A negative observation must commit before raising a hold in the caller.
    with store.get("service").write.task("production_ingest") as tx:
        return production_control.dispatch_configuration(tx, printer_id, attempt_id, observed)


def _configuration(client, record=None):
    snapshot = client.query({"configfile": ["settings", "warnings"]})
    config = snapshot.get("configfile", {})
    settings, warnings = config.get("settings"), config.get("warnings")
    backend = client.server_config()
    queue_config = backend.get("job_queue") if isinstance(backend, dict) else None
    klipper_version = client.info().get("software_version")
    moonraker_version = client.server_info().get("moonraker_version")
    if (not isinstance(settings, dict) or not settings or not isinstance(backend, dict)
            or not isinstance(klipper_version, str) or not klipper_version
            or not isinstance(moonraker_version, str) or not moonraker_version):
        raise DispatchHeld("configuration could not be fingerprinted")
    canonical = json.dumps({"settings": settings, "backend": backend, "klipper_version": klipper_version,
                            "moonraker_version": moonraker_version}, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True, allow_nan=False).encode("ascii")
    digest = hashlib.sha256(canonical).hexdigest()
    if record is not None and not record(digest):
        raise DispatchHeld("effective configuration changed or review is obsolete")
    queue = client._call("GET", "/server/job_queue/status")
    if (not isinstance(queue, dict) or warnings != [] or not isinstance(queue_config, dict)
            or queue_config.get("automatic_transition") is not False
            or queue_config.get("load_on_startup") is not False or queue.get("queued_jobs") != []
            or queue.get("queue_state") in ("ready", "starting")):
        raise DispatchHeld("backend ownership or configuration unverified")
    if any(key.lower() == "delayed_gcode" or key.lower().startswith("delayed_gcode ") for key in settings):
        raise DispatchHeld("delayed action ownership unverified")
    # Query ownership after the potentially slow config, version, queue and persistence reads.
    return digest, client.query({"print_stats": ["state", "filename"]}).get("print_stats", {})


def _open(client, method, path, *, data=None, headers=None):
    demo.stop()
    # File operations use the enrolled client's credentials, timeout and redirect policy, without an ambient proxy.
    req = request.Request(client.base + path, data=data, method=method, headers=client._headers() | (headers or {}))
    return client.open_enrolled(req)


def _remote_digest(client, filename, review):
    try:
        with _open(client, "GET", "/server/files/gcodes/" + filename) as response:
            return _digest(response, review.byte_count)
    except error.HTTPError as exc:
        if exc.code == 404:
            exc.close()
            return None
        raise DispatchHeld("staged content could not be verified") from None


def _upload(client, filename, review, artifact):
    # Moonraker only stages this deterministic filename. Both automatic starts and queueing must remain false.
    boundary = secrets.token_hex(24)
    fields = {"root": "gcodes", "print": "false", "checksum": review.artifact_digest}
    prefix = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                     for key, value in fields.items())
    prefix += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
               'Content-Type: application/octet-stream\r\n\r\n')
    head = prefix.encode("ascii")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")

    def chunks():
        yield head
        remaining = review.byte_count
        while remaining:
            chunk = artifact.read(min(_CHUNK, remaining))
            if not chunk:
                raise DispatchHeld("approved artifact is incomplete")
            remaining -= len(chunk)
            yield chunk
        yield tail

    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
               "Content-Length": str(len(head) + review.byte_count + len(tail))}
    with _open(client, "POST", "/server/files/upload", data=chunks(), headers=headers) as response:
        if response.status != 201:
            raise UncertainReceipt("stage receipt unavailable")
        raw = response.read(8193)
        if len(raw) > 8192:
            raise UncertainReceipt("stage receipt unavailable")
        reply = json.loads(raw)
    item = reply.get("item", {})
    if (reply.get("print_started") is not False or reply.get("print_queued") is not False
            or item.get("root") != "gcodes" or item.get("path") != filename or item.get("size") != review.byte_count):
        raise UncertainReceipt("stage receipt contradicts requested effect")


class KlipperDispatchPort:
    """A per-printer port. Durable review must succeed before the registered connection is consulted."""

    def __init__(self, family, printer_id):
        self._family = family
        self._printer_id = printer_id

    @property
    def guard_client(self):
        """Return the enrolled Moonraker production transport for conditional start-guard checks."""
        return self._family._need(self._printer_id).client.production_transport()

    def _context(self, attempt_id, operation, *, review=None):
        if operation in ("observe", "pause", "cancel"):
            service.require_capability("manual_execution", during_drain=True)
        else:
            service.require_capability("manual_execution")
        demo.stop()
        if review is None:
            review = _authorize_dispatch(self._printer_id, attempt_id, operation)
        filename = _filename(attempt_id, review)
        client = self._family._need(self._printer_id).client.production_transport()
        return client, filename, review, self._current(client, review, attempt_id)

    def inspect_preflight(self, attempt_id, *, review, during_drain=False):
        """Fetch live configuration digest and print stats outside DB locks before send admission."""
        if during_drain:
            service.require_capability("manual_execution", during_drain=True)
        else:
            service.require_capability("manual_execution")
        demo.stop()
        _filename(attempt_id, review)
        client = self._family._need(self._printer_id).client.production_transport()
        digest, stats = _configuration(
            client,
            lambda observed: _record_configuration(self._printer_id, attempt_id, observed),
        )
        if digest != review.configuration_digest:
            raise DispatchHeld("effective configuration changed")
        if self._family._need(self._printer_id).client.production_transport() is not client:
            raise DispatchHeld("printer registration changed")
        return {"configuration_digest": digest, "print_stats": stats}

    def _current(self, client, review, attempt_id):
        if self._family._need(self._printer_id).client.production_transport() is not client:
            raise DispatchHeld("printer registration changed")
        digest, stats = _configuration(client, lambda observed: _record_configuration(self._printer_id, attempt_id, observed))
        if digest != review.configuration_digest:
            raise DispatchHeld("effective configuration changed")
        if self._family._need(self._printer_id).client.production_transport() is not client:
            raise DispatchHeld("printer registration changed")
        return stats

    def stage(self, attempt_id, artifact, *, review=None, pre_send_check=None):
        client, filename, review, state = self._context(attempt_id, "stage", review=review)
        if state.get("state") not in ("standby", "complete", "cancelled"):
            raise DispatchHeld("printer is not idle")
        artifact.seek(0)
        if _digest(artifact, review.byte_count) != review.artifact_digest:
            raise DispatchHeld("approved artifact changed")
        existing = _remote_digest(client, filename, review)
        if existing is not None and existing != review.artifact_digest:
            raise DispatchHeld("owned filename contains different bytes")
        if existing is None:
            artifact.seek(0)
            if self._current(client, review, attempt_id).get("state") not in ("standby", "complete", "cancelled"):
                raise DispatchHeld("printer is not idle")
            from . import control_gate

            with control_gate.acquire_printer(
                self._printer_id,
                "stage",
                source="production",
                production_token=control_gate._ProductionGateToken(),
            ):
                if pre_send_check is not None:
                    pre_send_check()
                try:
                    _upload(client, filename, review, artifact)
                    if _remote_digest(client, filename, review) != review.artifact_digest:
                        raise UncertainReceipt("stage readback differs")
                except PreSendAborted:
                    raise
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, DispatchHeld):
                    raise UncertainReceipt("stage outcome requires reconciliation") from None
        return {"operation": "stage", "state": "verified", "artifact_digest": review.artifact_digest,
                "configuration_digest": review.configuration_digest, "configuration_revision": review.configuration_revision}

    def start(self, attempt_id, *, review=None, pre_send_check=None):
        client, filename, review, state = self._context(attempt_id, "start", review=review)
        if state.get("state") not in ("standby", "complete", "cancelled"):
            raise DispatchHeld("printer is not idle")
        if _remote_digest(client, filename, review) != review.artifact_digest:
            raise DispatchHeld("exact staged bytes unavailable")
        if self._current(client, review, attempt_id).get("state") not in ("standby", "complete", "cancelled"):
            raise DispatchHeld("printer is not idle")
        return self._send(client, "start", filename, pre_send_check=pre_send_check)

    def observe(self, attempt_id, *, review=None, pre_send_check=None):
        _, filename, _, state = self._context(attempt_id, "observe", review=review)
        phase = state.get("state")
        if state.get("filename") != filename or phase not in ("printing", "paused", "complete", "cancelled", "error"):
            return {"operation": "observe", "state": "unknown"}
        return {"operation": "observe", "state": phase}

    def resume(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "resume", review=review, pre_send_check=pre_send_check)

    def pause(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "pause", review=review, pre_send_check=pre_send_check)

    def cancel(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "cancel", review=review, pre_send_check=pre_send_check)

    def _control(self, attempt_id, operation, *, review=None, pre_send_check=None):
        client, filename, _, state = self._context(attempt_id, operation, review=review)
        if operation == "pause":
            phases = ("printing",)
        elif operation == "resume":
            phases = ("paused",)
        else:
            phases = ("printing", "paused")
        if state.get("filename") != filename or state.get("state") not in phases:
            raise DispatchHeld("physical run ownership unverified")
        return self._send(client, operation, filename, pre_send_check=pre_send_check)

    def _send(self, client, operation, filename, *, pre_send_check=None):
        if operation not in ("start", "resume", "pause", "cancel"):
            raise DispatchHeld("unsupported effect")
        from . import control_gate

        with control_gate.acquire_printer(
            self._printer_id,
            operation,
            source="production",
            production_token=control_gate._ProductionGateToken(),
        ):
            if pre_send_check is not None:
                pre_send_check()
            try:
                if operation == "start":
                    reply = client._call("POST", "/printer/print/start", body={"filename": filename})
                else:
                    reply = client._call("POST", "/printer/print/" + operation)
            except (OSError, http.client.HTTPException, moonraker.MoonrakerError):
                raise UncertainReceipt("command may have been sent; reconcile before any retry") from None
        if reply != "ok":
            raise UncertainReceipt("unrecognized command acknowledgement")
        return {"operation": operation, "state": "acknowledged"}


def _bambu_filename(attempt_id, review) -> str:
    _filename(attempt_id, review)
    return f"sw-{attempt_id.hex}-{review.artifact_digest}.gcode.3mf"


def _bambu_state(raw_state) -> str:
    return _BAMBU_STATE_MAP.get(str(raw_state or "").upper(), "unknown")


def _bambu_configuration(conn, printer, record=None) -> tuple[str, dict]:
    if getattr(conn, "state", None) != "connected":
        raise DispatchHeld("printer is not connected")
    if getattr(conn, "_developer_mode_needed", False):
        raise DispatchHeld("developer mode required")
    report = conn.report()
    if not isinstance(report, dict) or not report or not report.get("gcode_state"):
        raise DispatchHeld("configuration could not be fingerprinted")
    payload = {
        "serial": printer.serial,
        "model": getattr(conn, "model", None) or printer.model or "",
        "ip": printer.ip,
        "cert_sha256": getattr(printer, "cert_sha256", "") or "",
        "version": getattr(conn, "version_info", None) or report.get("upgrade_state") or {},
        "developer_mode_ok": True,
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    digest = hashlib.sha256(canonical).hexdigest()
    if record is not None and not record(digest):
        raise DispatchHeld("effective configuration changed or review is obsolete")
    return digest, {
        "state": _bambu_state(report.get("gcode_state")),
        "filename": str(report.get("subtask_name") or report.get("gcode_file") or ""),
    }


def _bambu_remote_digest(ftp_client, filename, review) -> str | None:
    entries = {entry.rsplit("/", 1)[-1] for entry in ftp_client.nlst("/")}
    if filename not in entries:
        return None
    raw = ftp_client.download(f"/{filename}", limit=review.byte_count)
    if len(raw) != review.byte_count:
        raise DispatchHeld("staged content length differs")
    return hashlib.sha256(raw).hexdigest()


class BambuDispatchPort:
    """Per-printer Bambu dispatch port using FTPS staging and LAN-only MQTT control."""

    def __init__(self, family, printer_id, *, ftps_factory=None):
        self._family = family
        self._printer_id = printer_id
        self._ftps_factory = ftps_factory

    @property
    def guard_client(self):
        """Bambu has no Moonraker guard client; conditional_device_guard fails closed."""
        return None

    def _resolve(self):
        try:
            return self._family._dispatch_connection(self._printer_id)
        except (connection.PrinterOffline, connection.UnknownPrinter, connection.NoReply, KeyError):
            raise DispatchHeld("printer unavailable") from None

    def _current(self, conn, printer, review, attempt_id):
        if self._resolve()[0] is not conn:
            raise DispatchHeld("printer registration changed")
        digest, stats = _bambu_configuration(
            conn, printer, lambda observed: _record_configuration(self._printer_id, attempt_id, observed)
        )
        if digest != review.configuration_digest:
            raise DispatchHeld("effective configuration changed")
        if self._resolve()[0] is not conn:
            raise DispatchHeld("printer registration changed")
        return stats

    def inspect_preflight(self, attempt_id, *, review, during_drain=False):
        """Fetch live configuration digest and print stats outside DB locks before send admission."""
        service.require_capability("manual_execution", during_drain=during_drain)
        demo.stop()
        _bambu_filename(attempt_id, review)
        conn, printer = self._resolve()
        digest, stats = _bambu_configuration(
            conn, printer, lambda observed: _record_configuration(self._printer_id, attempt_id, observed)
        )
        if digest != review.configuration_digest:
            raise DispatchHeld("effective configuration changed")
        if self._resolve()[0] is not conn:
            raise DispatchHeld("printer registration changed")
        return {"configuration_digest": digest, "print_stats": stats}

    def _context(self, attempt_id, operation, *, review=None):
        service.require_capability("manual_execution", during_drain=operation in ("observe", "pause", "cancel"))
        demo.stop()
        if review is None:
            review = _authorize_dispatch(self._printer_id, attempt_id, operation)
        filename = _bambu_filename(attempt_id, review)
        conn, printer = self._resolve()
        stats = self._current(conn, printer, review, attempt_id)
        return conn, printer, filename, review, stats

    def stage(self, attempt_id, artifact, *, review=None, pre_send_check=None):
        conn, printer, filename, review, state = self._context(attempt_id, "stage", review=review)
        if state.get("state") not in _BAMBU_IDLE_STATES:
            raise DispatchHeld("printer is not idle")
        artifact.seek(0)
        if _digest(artifact, review.byte_count) != review.artifact_digest:
            raise DispatchHeld("approved artifact changed")
        artifact.seek(0)
        payload_bytes = artifact.read()
        ftps_cls = self._ftps_factory or ftps.Client
        try:
            with ftps_cls(printer) as ftp:
                existing = _bambu_remote_digest(ftp, filename, review)
                if existing is not None and existing != review.artifact_digest:
                    raise DispatchHeld("owned filename contains different bytes")
                if existing is None:
                    if self._current(conn, printer, review, attempt_id).get("state") not in _BAMBU_IDLE_STATES:
                        raise DispatchHeld("printer is not idle")
                    from . import control_gate

                    with control_gate.acquire_printer(
                        self._printer_id,
                        "stage",
                        source="production",
                        production_token=control_gate._ProductionGateToken(),
                    ):
                        if pre_send_check is not None:
                            pre_send_check()
                        try:
                            ftp.upload(f"/{filename}", payload_bytes)
                            if _bambu_remote_digest(ftp, filename, review) != review.artifact_digest:
                                raise UncertainReceipt("stage readback differs")
                        except PreSendAborted:
                            raise
                        except (ftps.FtpsError, OSError, DispatchHeld):
                            raise UncertainReceipt("stage outcome requires reconciliation") from None
        except tlspin.CertChanged:
            raise DispatchHeld("printer certificate changed") from None
        except ftps.FtpsError:
            raise DispatchHeld("staged content could not be verified") from None
        return {
            "operation": "stage",
            "state": "verified",
            "artifact_digest": review.artifact_digest,
            "configuration_digest": review.configuration_digest,
            "configuration_revision": review.configuration_revision,
        }

    def start(self, attempt_id, *, review=None, pre_send_check=None):
        conn, printer, filename, review, state = self._context(attempt_id, "start", review=review)
        if state.get("state") not in _BAMBU_IDLE_STATES:
            raise DispatchHeld("printer is not idle")
        ftps_cls = self._ftps_factory or ftps.Client
        try:
            with ftps_cls(printer) as ftp:
                if _bambu_remote_digest(ftp, filename, review) != review.artifact_digest:
                    raise DispatchHeld("exact staged bytes unavailable")
        except tlspin.CertChanged:
            raise DispatchHeld("printer certificate changed") from None
        except ftps.FtpsError:
            raise DispatchHeld("exact staged bytes unavailable") from None
        if self._current(conn, printer, review, attempt_id).get("state") not in _BAMBU_IDLE_STATES:
            raise DispatchHeld("printer is not idle")
        from . import control_gate

        cmd = {
            "print": {
                "command": "project_file",
                "param": _BAMBU_GCODE_PARAM,
                "url": f"ftp:///{filename}",
                "file": "",
                "md5": "",
                "subtask_name": filename,
                "project_id": "0",
                "profile_id": "0",
                "task_id": "0",
                "subtask_id": "0",
                "bed_type": "auto",
                "use_ams": True,
                "bed_levelling": False,
                "flow_cali": False,
                "vibration_cali": False,
                "layer_inspect": False,
                "timelapse": False,
            }
        }
        with control_gate.acquire_printer(
            self._printer_id,
            "start",
            source="production",
            production_token=control_gate._ProductionGateToken(),
        ):
            if pre_send_check is not None:
                pre_send_check()
            try:
                reply = conn.publish(cmd, connection.COMMAND_TIMEOUT)
            except (connection.PrinterOffline, connection.NoReply, OSError):
                raise UncertainReceipt("command outcome requires reconciliation") from None
        if reply is None:
            raise UncertainReceipt("start acknowledgement lost")
        if connection._developer_mode_refusal(reply):
            raise DispatchHeld("developer mode required")
        if str(reply.get("result", "")).lower() == "success":
            return {"operation": "start", "state": "acknowledged"}
        raise UncertainReceipt("unrecognized command acknowledgement")

    def observe(self, attempt_id, *, review=None, pre_send_check=None):
        del pre_send_check
        _, _, filename, _, state = self._context(attempt_id, "observe", review=review)
        phase = state.get("state")
        if state.get("filename") != filename or phase not in ("printing", "paused", "complete", "cancelled"):
            return {"operation": "observe", "state": "unknown"}
        return {"operation": "observe", "state": phase}

    def pause(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "pause", review=review, pre_send_check=pre_send_check)

    def resume(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "resume", review=review, pre_send_check=pre_send_check)

    def cancel(self, attempt_id, *, review=None, pre_send_check=None):
        return self._control(attempt_id, "cancel", review=review, pre_send_check=pre_send_check)

    def _control(self, attempt_id, operation, *, review=None, pre_send_check=None):
        conn, _, filename, _, state = self._context(attempt_id, operation, review=review)
        if operation == "pause":
            phases = ("printing",)
        elif operation == "resume":
            phases = ("paused",)
        else:
            phases = ("printing", "paused")
        if state.get("filename") != filename or state.get("state") not in phases:
            raise DispatchHeld("physical run ownership unverified")
        from . import control_gate

        action = {"pause": "pause", "resume": "resume", "cancel": "stop"}[operation]
        with control_gate.acquire_printer(
            self._printer_id,
            operation,
            source="production",
            production_token=control_gate._ProductionGateToken(),
        ):
            if pre_send_check is not None:
                pre_send_check()
            try:
                res = conn.command(action, connection.COMMAND_TIMEOUT)
            except (connection.PrinterOffline, connection.NoReply, OSError):
                raise UncertainReceipt("command outcome requires reconciliation") from None
        if isinstance(res, dict) and res.get("ok") is True:
            return {"operation": operation, "state": "acknowledged"}
        reply = res.get("reply", {}) if isinstance(res, dict) else {}
        if isinstance(reply, dict) and connection._developer_mode_refusal(reply):
            raise DispatchHeld("developer mode required")
        raise UncertainReceipt("unrecognized command acknowledgement")



