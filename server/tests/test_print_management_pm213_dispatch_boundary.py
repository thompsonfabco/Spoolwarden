"""PM-213 isolated manual dispatch, AT-089 queue/macro rejection, and legacy path enforcement proofs."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import sqlite3
import threading
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, native_inventory_service, pairing, rule_execution
from spoolwarden.api import create_app
from spoolwarden.bridge.family import Printers
from spoolwarden.bridge.klipper import moonraker
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.cli import printer_map as cli_printer_map
from spoolwarden.plugins.print_management import admission_anchor, control_gate, dispatch, dispatch_ports, service
from test_print_management_control_gate import _DummyBambuManager, _activate_pm, _seed_managed_printer
from test_print_management_dispatch import _seed_dispatch_station


_CANONICAL_SETTINGS = {"printer": {"kinematics": "corexy"}, "gcode_macro reviewed": {"gcode": "; reviewed"}}  # Baseline Klipper config settings.
_CANONICAL_BACKEND = {"job_queue": {"automatic_transition": False, "load_on_startup": False}}  # Baseline Moonraker backend config.
_KLIPPER_VERSION = "v0.12.0-pm213"  # Mock Klipper software version string.
_MOONRAKER_VERSION = "v0.9.3-pm213"  # Mock Moonraker server version string.


def _canonical_digest(settings: dict, backend: dict) -> str:
    """Compute the SHA-256 configuration digest matching dispatch_ports._configuration()."""
    canonical = json.dumps(
        {
            "settings": settings,
            "backend": backend,
            "klipper_version": _KLIPPER_VERSION,
            "moonraker_version": _MOONRAKER_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


class _MockMoonrakerState:
    """Mutable state and request log for the local mock Moonraker HTTP server."""

    def __init__(self) -> None:
        self.settings: dict = {
            "printer": dict(_CANONICAL_SETTINGS["printer"]),
            "gcode_macro reviewed": dict(_CANONICAL_SETTINGS["gcode_macro reviewed"]),
        }  # Klipper configfile settings snapshot.
        self.warnings: list[object] = []  # Klipper configfile warnings list.
        self.backend: dict = {"job_queue": dict(_CANONICAL_BACKEND["job_queue"])}  # Moonraker server config.
        self.queue_state: str | None = "paused"  # Moonraker job_queue state.
        self.queued_jobs: list[dict] = []  # Resident Moonraker job_queue entries.
        self.print_stats: dict = {"state": "standby", "filename": ""}  # Current Klipper print_stats.
        self.files: dict[str, bytes] = {}  # Staged gcodes files keyed by filename.
        self.requests: list[tuple[str, str]] = []  # Ordered (method, path) HTTP log.
        self.delete_requests: list[tuple[str, str]] = []  # Any DELETE HTTP requests observed.
        self.queue_mutations: list[tuple[str, str]] = []  # Any mutating job_queue requests observed.


class _MockMoonrakerServer:
    """Context manager running a real local HTTP mock Moonraker server on 127.0.0.1."""

    def __init__(self) -> None:
        self.state = _MockMoonrakerState()  # Shared state mutated and inspected by tests.
        self._server: ThreadingHTTPServer | None = None  # Underlying stdlib HTTP server.
        self._thread: threading.Thread | None = None  # Background server thread.
        self.port: int = 0  # Ephemeral bound TCP port.

    def __enter__(self) -> "_MockMoonrakerServer":
        state = self.state

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0"))
                return self.rfile.read(length) if length > 0 else b""

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                state.requests.append(("GET", path))
                if path == "/printer/info":
                    self._send_json(200, {"result": {"software_version": _KLIPPER_VERSION}})
                elif path == "/server/info":
                    self._send_json(200, {"result": {"moonraker_version": _MOONRAKER_VERSION}})
                elif path == "/server/config":
                    self._send_json(200, {"result": {"config": state.backend}})
                elif path == "/server/job_queue/status":
                    payload = {"queued_jobs": list(state.queued_jobs)}
                    if state.queue_state is not None:
                        payload["queue_state"] = state.queue_state
                    self._send_json(200, {"result": payload})
                elif path.startswith("/server/files/gcodes/"):
                    name = path.removeprefix("/server/files/gcodes/")
                    if name not in state.files:
                        self._send_json(404, {"error": {"message": "not found"}})
                        return
                    raw = state.files[name]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._send_json(404, {"error": {"message": "unknown"}})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                state.requests.append(("POST", path))
                raw = self._read_body()
                if path.startswith("/server/job_queue/"):
                    state.queue_mutations.append(("POST", path))
                    self._send_json(500, {"error": {"message": "unexpected queue mutation"}})
                    return
                if path == "/printer/objects/query":
                    objs = json.loads(raw).get("objects", {})
                    status = {}
                    if "configfile" in objs:
                        status["configfile"] = {"settings": state.settings, "warnings": state.warnings}
                    if "print_stats" in objs:
                        status["print_stats"] = dict(state.print_stats)
                    self._send_json(200, {"result": {"status": status}})
                elif path == "/server/files/upload":
                    from email.parser import BytesParser
                    from email.policy import default

                    ctype = self.headers.get("Content-Type", "")
                    doc = BytesParser(policy=default).parsebytes(
                        b"Content-Type: " + ctype.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw
                    )
                    parts = {part.get_param("name", header="content-disposition"): part for part in doc.iter_parts()}
                    assert parts["root"].get_content() == "gcodes"
                    assert parts["print"].get_content() == "false"
                    name = parts["file"].get_filename()
                    content = parts["file"].get_payload(decode=True)
                    assert hashlib.sha256(content).hexdigest() == parts["checksum"].get_content()
                    state.files[name] = content
                    self._send_json(
                        201,
                        {
                            "print_started": False,
                            "print_queued": False,
                            "item": {"root": "gcodes", "path": name, "size": len(content)},
                        },
                    )
                elif path == "/printer/print/start":
                    body = json.loads(raw)
                    state.print_stats = {"state": "printing", "filename": body["filename"]}
                    self._send_json(200, {"result": "ok"})
                elif path in ("/printer/print/pause", "/printer/print/resume", "/printer/print/cancel"):
                    op = path.rsplit("/", 1)[-1]
                    state.print_stats["state"] = {"pause": "paused", "resume": "printing", "cancel": "cancelled"}[op]
                    self._send_json(200, {"result": "ok"})
                else:
                    self._send_json(404, {"error": {"message": "unknown"}})

            def do_DELETE(self) -> None:
                path = urlparse(self.path).path
                state.requests.append(("DELETE", path))
                state.delete_requests.append(("DELETE", path))
                if path.startswith("/server/job_queue/"):
                    state.queue_mutations.append(("DELETE", path))
                self._send_json(500, {"error": {"message": "delete forbidden"}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


def _build_port(client: moonraker.MoonrakerClient, printer_id: str) -> dispatch_ports.KlipperDispatchPort:
    """Create a KlipperDispatchPort bound to the given MoonrakerClient."""
    family = object.__new__(KlipperFamily)
    family._need = lambda pid: SimpleNamespace(client=client)
    return dispatch_ports.KlipperDispatchPort(family, printer_id)


@pytest.mark.parametrize(
    "case",
    [
        "non_empty_queued_jobs",
        "queue_state_ready",
        "queue_state_starting",
        "automatic_transition_true",
        "load_on_startup_true",
        "delayed_gcode_named",
        "delayed_gcode_bare",
        "configfile_warnings",
    ],
)
def test_at089_backend_queue_and_delayed_gcode_matrix(monkeypatch, case):
    """AT-089: fail-closed rejection with zero queue mutation across all unsafe backend/config states."""
    monkeypatch.setattr(dispatch_ports.service, "require_capability", lambda *a, **kw: None)
    monkeypatch.setattr(dispatch_ports.demo, "stop", lambda: None)
    monkeypatch.setattr(dispatch_ports, "_record_configuration", lambda *a, **kw: True)
    monkeypatch.setattr(
        dispatch_ports,
        "_authorize_dispatch",
        lambda printer_id, attempt_id, op: review,
    )

    with _MockMoonrakerServer() as srv:
        client = moonraker.Moonraker("127.0.0.1", srv.port)
        attempt = UUID("a1b2c3d4-1111-2222-3333-444455556666")
        artifact = b"; at089 reference gcode\n"
        if case == "automatic_transition_true":
            srv.state.backend["job_queue"]["automatic_transition"] = True
        elif case == "load_on_startup_true":
            srv.state.backend["job_queue"]["load_on_startup"] = True
        elif case == "delayed_gcode_named":
            srv.state.settings["delayed_gcode auto_resume"] = {"gcode": "M117 auto"}
        elif case == "delayed_gcode_bare":
            srv.state.settings["delayed_gcode"] = {"gcode": "M117 bare"}
        elif case == "configfile_warnings":
            srv.state.warnings = ["deprecated option in printer.cfg"]
        elif case == "non_empty_queued_jobs":
            srv.state.queued_jobs = [{"job_id": "op-job-1", "filename": "operator-owned.gcode"}]
        elif case == "queue_state_ready":
            srv.state.queue_state = "ready"
        elif case == "queue_state_starting":
            srv.state.queue_state = "starting"

        cfg_digest = _canonical_digest(srv.state.settings, srv.state.backend)
        review = dispatch_ports.DispatchReview(
            artifact_digest=hashlib.sha256(artifact).hexdigest(),
            byte_count=len(artifact),
            configuration_digest=cfg_digest,
            configuration_revision=1,
        )
        port = _build_port(client, "printer-at089")

        with pytest.raises(dispatch_ports.DispatchHeld):
            port.stage(attempt, io.BytesIO(artifact))

        assert srv.state.delete_requests == []
        assert srv.state.queue_mutations == []
        assert not any(path == "/server/files/upload" for _, path in srv.state.requests)
        assert not any(path == "/printer/print/start" for _, path in srv.state.requests)
        if case == "non_empty_queued_jobs":
            assert srv.state.queued_jobs == [{"job_id": "op-job-1", "filename": "operator-owned.gcode"}]


def test_at089_backend_restart_and_job_completion_blocks_resident_queue_competition(monkeypatch):
    """AT-089: after backend restart + job completion, resident queue remains blocked and untouched."""
    monkeypatch.setattr(dispatch_ports.service, "require_capability", lambda *a, **kw: None)
    monkeypatch.setattr(dispatch_ports.demo, "stop", lambda: None)
    monkeypatch.setattr(dispatch_ports, "_record_configuration", lambda *a, **kw: True)
    monkeypatch.setattr(control_gate, "acquire_printer", lambda *a, **kw: _noop_ctx())

    with _MockMoonrakerServer() as srv:
        client = moonraker.Moonraker("127.0.0.1", srv.port)
        port = _build_port(client, "printer-at089-restart")
        attempt1 = UUID("11111111-2222-3333-4444-555566667777")
        artifact1 = b"; first managed print\n"
        cfg_digest = _canonical_digest(srv.state.settings, srv.state.backend)
        review1 = dispatch_ports.DispatchReview(
            artifact_digest=hashlib.sha256(artifact1).hexdigest(),
            byte_count=len(artifact1),
            configuration_digest=cfg_digest,
            configuration_revision=1,
        )
        monkeypatch.setattr(dispatch_ports, "_authorize_dispatch", lambda *a: review1)

        assert port.stage(attempt1, io.BytesIO(artifact1))["state"] == "verified"
        assert port.start(attempt1)["state"] == "acknowledged"
        assert srv.state.print_stats["state"] == "printing"

        # Simulate backend restart + completion while a resident Moonraker queue entry is present.
        srv.state.print_stats["state"] = "complete"
        assert port.observe(attempt1)["state"] == "complete"
        srv.state.queued_jobs = [{"job_id": "resident-1", "filename": "resident-other.gcode"}]
        srv.state.queue_state = "ready"

        attempt2 = UUID("22222222-3333-4444-5555-666677778888")
        artifact2 = b"; second managed print\n"
        review2 = dispatch_ports.DispatchReview(
            artifact_digest=hashlib.sha256(artifact2).hexdigest(),
            byte_count=len(artifact2),
            configuration_digest=cfg_digest,
            configuration_revision=1,
        )
        monkeypatch.setattr(dispatch_ports, "_authorize_dispatch", lambda *a: review2)

        with pytest.raises(dispatch_ports.DispatchHeld):
            port.stage(attempt2, io.BytesIO(artifact2))

        assert srv.state.delete_requests == []
        assert srv.state.queue_mutations == []
        assert srv.state.queued_jobs == [{"job_id": "resident-1", "filename": "resident-other.gcode"}]


class _noop_ctx:
    """Minimal no-op context manager for isolated unit-level port tests."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_pm213_legacy_cli_ha_rules_and_native_listener_refusal_while_managed(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Legacy Hub, CLI, HA, rule executor, and native-listener bypasses refuse with zero transport send."""
    db = pg_role_conn("sw_owner", autocommit=True)
    cfg = _activate_pm(tmp_path, monkeypatch)
    _, operator, _, _, _, attempt, printer, _, _ = _seed_managed_printer(db, pg_store, maintenance_locked=False)
    sends: list[tuple[str, object]] = []

    class _FakeKlipper(KlipperFamily):
        def _send_command(self, pid, action):
            sends.append(("klipper_cmd", pid, action))
            return {"ok": True}

    klipper_fam = _FakeKlipper(spoolman=object())
    bambu_mgr = _DummyBambuManager(printer)

    class _FakePrinters(Printers):
        def __init__(self):
            self._providers = {}  # Empty provider map for Printers.extension_names().

        def state(self, *a, **kw):
            return {}

        def family_of(self, pid):
            return "bambu" if pid == printer else "klipper"

        def command(self, pid, action):
            with control_gate.acquire_printer(pid, action):
                sends.append(("printers_cmd", pid, action))
                return {"ok": True}

        def map_slots(self, pid, **kwargs):
            with control_gate.acquire_printer(pid, "map_start"):
                sends.append(("map_slots", pid))
                return {"ok": True}

        def load_slot(self, pid, label, **kwargs):
            with control_gate.acquire_printer(pid, "load"):
                sends.append(("load_slot", pid, label))
                return {"ok": True}

    printers = _FakePrinters()
    pairing.make_cert("pm213-hub", [], tmp_path / "etc")
    device_token = pairing.redeem_code(pairing.issue().code)
    ha_token = pairing.redeem_code(pairing.issue(role=pairing.HA_CONTROL_ROLE).code)
    monkeypatch.setattr(
        "spoolwarden.api.routes_printers._known",
        lambda pid: SimpleNamespace(serial=pid, family="bambu", configured=True),
    )
    monkeypatch.setattr(
        "spoolwarden.api.routes_bridge._known",
        lambda pid: SimpleNamespace(serial=pid, family="bambu", configured=True),
    )
    monkeypatch.setattr(
        "spoolwarden.bridge.registry.load",
        lambda: {printer: SimpleNamespace(serial=printer, name=printer, family="bambu", configured=True)},
    )

    with TestClient(create_app(sm=object(), printers=printers)) as client:
        # Legacy /api/printers/* blocked for device, HA, and operator tokens.
        for tok in (device_token, ha_token, operator):
            res = client.post(
                f"/api/printers/{printer}/command",
                headers={"Authorization": f"Bearer {tok}"},
                json={"action": "pause"},
            )
            assert res.status_code == 409
            assert res.json().get("error") == "production_control_blocked"

        # HA token cannot reach production dispatch routes (403 forbidden).
        ha_prod = client.post(
            f"/api/production/v1/attempts/{attempt}/start",
            headers={"Authorization": f"Bearer {ha_token}"},
            json={"revision": 1},
        )
        assert ha_prod.status_code == 403

        # Disallowed native/gateway submit route refused (404 not_found).
        native_submit = client.post(
            "/api/production/v1/gateway/endpoints/sample/submit",
            headers={"Authorization": f"Bearer {operator}"},
            json={},
        )
        assert native_submit.status_code == 404

    # CLI printer_map._map_direct blocked while managed.
    class _GatedMapper:
        def run(self, serial, on_step=None):
            with control_gate.acquire_printer(serial, "map_start"):
                sends.append(("cli_map", serial))
                return {}

    p_info = SimpleNamespace(serial=printer, family="bambu", configured=True, ip=None)
    monkeypatch.setattr("spoolwarden.cli.printer_map.registry.load", lambda: {printer: p_info})
    monkeypatch.setattr("spoolwarden.cli.printer_map.registry.display_name", lambda p: p.serial)
    mapping_stub = SimpleNamespace(
        Mapper=lambda *a, **kw: _GatedMapper(),
        LoadRunning=type("LoadRunning", (Exception,), {}),
        AlreadyRunning=type("AlreadyRunning", (Exception,), {}),
        CertChanged=type("CertChanged", (Exception,), {}),
    )
    rc = cli_printer_map._map_direct(
        printer,
        p_info,
        lambda *a, **kw: SimpleNamespace(
            sync=lambda: None,
            wait_settled=lambda *a: "connected",
            wait_report=lambda *a: {},
            stop=lambda: None,
        ),
        mapping_stub,
        type("PrinterOffline", (Exception,), {}),
        type("UnknownPrinter", (Exception,), {}),
        type("PrinterBusy", (Exception,), {}),
    )
    assert rc == 1

    # Rule executor with forbid_printer_actuation refuses any printer actuation.
    with control_gate.forbid_printer_actuation():
        with pytest.raises(control_gate.ControlBlocked):
            with control_gate.acquire_printer(printer, "pause"):
                sends.append(("forbid_direct", printer))

    monkeypatch.setattr(
        rule_execution,
        "configured_registry",
        lambda _cfg: {
            "test.actuate": SimpleNamespace(
                authorize=lambda _intent, _caller: True,
                audit=lambda _intent, _status, _caller: True,
                execute=lambda _intent: control_gate.acquire_printer("unmanaged-1", "pause").__enter__(),
            )
        },
    )
    journal = SimpleNamespace(execute_one=lambda authorize, execute, audit: execute(SimpleNamespace(action="test.actuate")))
    with pytest.raises(control_gate.ControlBlocked):
        rule_execution.execute_one(journal, cfg, {"id": "op"}, permission=lambda _c, _i: True)

    # Native-listener (--moonraker-bind) refuses any non-spool/use bypass path (never 2xx).
    native_db = tmp_path / "native.db"
    sqlite3.connect(native_db).close()
    with TestClient(native_inventory_service.create_app(native_db, moonraker_only=True)) as native_client:
        for path in (
            f"/api/printers/{printer}/command",
            f"/api/production/v1/attempts/{attempt}/start",
            "/printer/print/start",
            "/server/files/upload",
        ):
            r = native_client.post(path, json={"action": "pause"})
            assert r.status_code in (400, 403, 404)

    with pytest.raises(control_gate.ControlBlocked):
        klipper_fam.command(printer, "pause")
    with pytest.raises(control_gate.ControlBlocked):
        bambu_mgr.command(printer, "pause")
    assert sends == []
    assert bambu_mgr.sends == []


def test_pm213_isolated_manual_dispatch_strict_route_mediation(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """KlipperDispatchPort + local mock Moonraker HTTP server proves strict Hub route mediation."""
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    artifact = b"; pm213 mediated manual dispatch\n"
    with _MockMoonrakerServer() as srv:
        from spoolwarden.plugins.print_management.fleet import PhysicalSnapshot as _PhysicalSnapshot

        cfg_digest = _canonical_digest(srv.state.settings, srv.state.backend)
        monkeypatch.setattr("test_print_management_dispatch._CONFIG_DIGEST", cfg_digest)
        monkeypatch.setattr(
            "test_print_management_dispatch.PhysicalSnapshot",
            lambda tool, slot, mapping, _cfg, phys: _PhysicalSnapshot(tool, slot, mapping, cfg_digest, phys),
        )
        _, operator, _, _, plate, attempt, printer, circuit, _, epoch = _seed_dispatch_station(
            db, pg_store, initial_phase="not_started", artifact_bytes=artifact
        )
        digest = hashlib.sha256(artifact).hexdigest()
        artifacts_dir = tmp_path / "state" / "production" / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        (artifacts_dir / digest).write_bytes(artifact)
        mr_client = moonraker.Moonraker("127.0.0.1", srv.port)
        port = _build_port(mr_client, printer)

        # Direct/unqualified port call without Hub authorization refuses before any HTTP traffic.
        with pytest.raises(dispatch_ports.DispatchHeld, match="unqualified"):
            port.stage(attempt, io.BytesIO(artifact))
        with pytest.raises(dispatch_ports.DispatchHeld, match="unqualified"):
            port.start(attempt)
        assert srv.state.requests == []

        monkeypatch.setattr(admission_anchor, "read", lambda: epoch)
        printers = SimpleNamespace(
            state=lambda *a, **kw: {},
            production_dispatch_port=lambda pid: port if pid == printer else None,
        )

        # Stage and start strictly mediated through Hub HTTP routes -> dispatch.execute_command -> KlipperDispatchPort.
        with TestClient(create_app(sm=object(), printers=printers)) as client:
            stage_res = client.post(
                f"/api/production/v1/attempts/{attempt}/stage",
                headers={"Authorization": f"Bearer {operator}"},
                json={"revision": 1, "circuit_id": str(circuit), "circuit_revision": 1},
            )
            assert stage_res.status_code == 202, stage_res.text
            stage_cmd_id = UUID(stage_res.json()["command_id"])

            exec_stage = dispatch.execute_command(printers, stage_cmd_id, worker_id="pm213-stage")
            assert exec_stage["outcome"] == "ok" and exec_stage["state"] == "confirmed"
            assert ("POST", "/server/files/upload") in srv.state.requests
            assert not any(path == "/printer/print/start" for _, path in srv.state.requests)

            # Seed readiness for the staged attempt and mediate start through Hub.
            rdy_id = uuid4()
            enr, owner_id, project_key, plate_rev, qual_id, idle_epoch = db.execute(
                "SELECT t.generation, pl.owner_id, pl.project_key, pl.revision, a.qualification_id, g.idle_epoch "
                "FROM production.endpoint_target_revision t "
                "JOIN production.plate pl ON pl.plate_id=%s "
                "JOIN production.attempt a ON a.attempt_id=%s "
                "JOIN production.printer_guard g ON g.printer_id=t.target_id "
                "WHERE t.kind='physical' AND t.target_id=%s",
                (plate, attempt, printer),
            ).fetchone()
            snap_json = json.dumps(
                {
                    "nozzle": "nozzle-1",
                    "feed": "feed-0",
                    "mapping": "mapping-1",
                    "configuration": cfg_digest,
                    "physical": "physical-1",
                }
            )
            db.execute(
                "UPDATE production.printer_guard "
                "SET ready_report=now(), ready_enrollment=%s, ready_snapshot=%s::jsonb "
                "WHERE printer_id=%s",
                (enr, snap_json, printer),
            )
            db.execute(
                "INSERT INTO production.readiness("
                "readiness_id, printer_id, plate_id, owner_id, project_key, checker_id, "
                "idle_generation, configuration_revision, circuit_id, circuit_revision, tool_slot, "
                "checked_at, expires_at, snapshot, plate_revision, qualification_id, checklist) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, 1, 'nozzle-1', "
                "now(), now() + interval '10 minutes', %s::jsonb, %s, %s, "
                "'{\"bed_cleared\":true,\"plate_checked\":true,\"tool_checked\":true,"
                "\"filament_checked\":true,\"area_safe\":true}'::jsonb)",
                (rdy_id, printer, plate, owner_id, project_key, owner_id, idle_epoch, circuit, snap_json, plate_rev, qual_id),
            )
            start_res = client.post(
                f"/api/production/v1/attempts/{attempt}/start",
                headers={"Authorization": f"Bearer {operator}"},
                json={"revision": 3, "readiness_id": str(rdy_id), "circuit_id": str(circuit), "circuit_revision": 1},
            )
            assert start_res.status_code == 202, start_res.text
            start_cmd_id = UUID(start_res.json()["command_id"])

            exec_start = dispatch.execute_command(printers, start_cmd_id, worker_id="pm213-start")
            assert exec_start["outcome"] == "ok" and exec_start["state"] == "acknowledged"
            assert ("POST", "/printer/print/start") in srv.state.requests
            assert srv.state.delete_requests == []
            assert srv.state.queue_mutations == []


class _TrapHTTPServer:
    """Local HTTP server recording any unexpected requests (redirect target, proxy, or non-enrolled host)."""

    def __init__(self, status_code: int = 200, location: str | None = None, body: bytes = b"") -> None:
        self.status_code = status_code  # HTTP status returned to any incoming request.
        self.location = location  # Optional Location header for redirect-refusal tests.
        self.body = body  # Optional response payload bytes.
        self.requests: list[tuple[str, str, dict[str, str]]] = []  # Recorded (method, path, headers).
        self._server: ThreadingHTTPServer | None = None  # Underlying stdlib HTTP server.
        self._thread: threading.Thread | None = None  # Background server thread.
        self.port: int = 0  # Ephemeral bound TCP port.

    def __enter__(self) -> "_TrapHTTPServer":
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _handle(self, method: str) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((method, urlparse(self.path).path, headers))
                self.send_response(parent.status_code)
                if parent.location is not None:
                    self.send_header("Location", parent.location)
                if parent.body:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(parent.body)))
                self.end_headers()
                if parent.body:
                    self.wfile.write(parent.body)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_CONNECT(self) -> None:
                self._handle("CONNECT")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


def test_at089_outbound_transport_isolation_no_redirect_proxy_or_ambient_credentials(monkeypatch, tmp_path):
    """AT-089: production_transport() and KlipperDispatchPort refuse 3xx redirects, proxies, and ambient creds."""
    import urllib.request

    monkeypatch.setattr(dispatch_ports.service, "require_capability", lambda *a, **kw: None)
    monkeypatch.setattr(dispatch_ports.demo, "stop", lambda: None)
    monkeypatch.setattr(dispatch_ports, "_record_configuration", lambda *a, **kw: True)

    # 1. _NoRedirect refuses HTTP 3xx on both Moonraker.production_transport() and KlipperDispatchPort.
    with _TrapHTTPServer(status_code=200) as redirect_target:
        with _TrapHTTPServer(
            status_code=302,
            location=f"http://127.0.0.1:{redirect_target.port}/hijacked",
        ) as redirector:
            client = moonraker.Moonraker("127.0.0.1", redirector.port)
            transport = client.production_transport()
            assert any(isinstance(h, moonraker._NoRedirect) for h in transport._direct_opener.handlers)
            with pytest.raises(moonraker.MoonrakerError, match="redirect"):
                transport._call("GET", "/server/info")

            attempt = UUID("33333333-4444-5555-6666-777788889999")
            artifact = b"; at089 redirect refusal\n"
            review = dispatch_ports.DispatchReview(
                artifact_digest=hashlib.sha256(artifact).hexdigest(),
                byte_count=len(artifact),
                configuration_digest="0" * 64,
                configuration_revision=1,
            )
            monkeypatch.setattr(dispatch_ports, "_authorize_dispatch", lambda *a: review)
            port = _build_port(client, "printer-at089-redirect")
            with pytest.raises(moonraker.MoonrakerError, match="redirect"):
                port.stage(attempt, io.BytesIO(artifact))
            assert redirect_target.requests == []

    # 2. HTTP_PROXY / HTTPS_PROXY are suppressed via ProxyHandler({}) and ambient .netrc credentials are ignored.
    netrc_path = tmp_path / "ambient.netrc"
    netrc_path.write_text("machine 127.0.0.1 login ambient-user password ambient-secret\n", encoding="utf-8")
    monkeypatch.setenv("NETRC", str(netrc_path))

    with _TrapHTTPServer(status_code=200) as proxy_trap, _MockMoonrakerServer() as srv:
        proxy_url = f"http://127.0.0.1:{proxy_trap.port}"
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            monkeypatch.setenv(var, proxy_url)

        client = moonraker.Moonraker("127.0.0.1", srv.port, api_key="enrolled-api-key")
        transport = client.production_transport()
        assert all(
            not isinstance(h, urllib.request.ProxyHandler) or h.proxies == {}
            for h in transport._direct_opener.handlers
        )
        assert not any(
            isinstance(h, (urllib.request.HTTPBasicAuthHandler, urllib.request.HTTPCookieProcessor))
            for h in transport._direct_opener.handlers
        )

        # Verify direct request succeeds without touching proxy_trap.
        info = transport._call("GET", "/server/info")
        assert info["moonraker_version"] == _MOONRAKER_VERSION
        assert proxy_trap.requests == []

        # Verify no ambient Authorization/Cookie headers are sent even with NETRC configured.
        with _TrapHTTPServer(
            status_code=200,
            body=json.dumps({"result": {"moonraker_version": _MOONRAKER_VERSION}}).encode("utf-8"),
        ) as header_spy:
            spy_transport = moonraker.Moonraker("127.0.0.1", header_spy.port, api_key="enrolled-api-key").production_transport()
            assert spy_transport._call("GET", "/server/info")["moonraker_version"] == _MOONRAKER_VERSION
            assert len(header_spy.requests) == 1
            _, _, hdrs = header_spy.requests[0]
            assert hdrs.get("x-api-key") == "enrolled-api-key"
            assert "authorization" not in hdrs
            assert "cookie" not in hdrs

        # Also verify KlipperDispatchPort.stage() succeeds directly with proxy env vars set.
        monkeypatch.setattr(control_gate, "acquire_printer", lambda *a, **kw: _noop_ctx())
        artifact = b"; at089 direct proxy-free stage\n"
        cfg_digest = _canonical_digest(srv.state.settings, srv.state.backend)
        review = dispatch_ports.DispatchReview(
            artifact_digest=hashlib.sha256(artifact).hexdigest(),
            byte_count=len(artifact),
            configuration_digest=cfg_digest,
            configuration_revision=1,
        )
        monkeypatch.setattr(dispatch_ports, "_authorize_dispatch", lambda *a: review)
        port = _build_port(client, "printer-at089-direct")
        staged = port.stage(UUID("44444444-5555-6666-7777-888899990000"), io.BytesIO(artifact))
        assert staged["state"] == "verified"
        assert proxy_trap.requests == []

        # 3. Non-enrolled URL / client identity swap mid-flight is refused before any upload or start.
        other_client = moonraker.Moonraker("127.0.0.1", proxy_trap.port)
        calls = 0
        family = object.__new__(KlipperFamily)

        def _swapping_need(_pid):
            nonlocal calls
            calls += 1
            return SimpleNamespace(client=client if calls == 1 else other_client)

        family._need = _swapping_need
        swapping_port = dispatch_ports.KlipperDispatchPort(family, "printer-at089-swap")
        with pytest.raises(dispatch_ports.DispatchHeld, match="printer registration changed"):
            swapping_port.inspect_preflight(UUID("55555555-6666-7777-8888-999900001111"), review=review)
        assert proxy_trap.requests == []
