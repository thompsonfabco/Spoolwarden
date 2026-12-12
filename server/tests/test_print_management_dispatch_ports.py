"""First-family staging and control contracts exercised over an isolated in-memory Moonraker transport."""
import hashlib
import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from uuid import UUID

import pytest

from spoolwarden.bridge import connection as bambu_connection
from spoolwarden.bridge import tlspin
from spoolwarden.bridge.family import Printers
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.bridge.registry import Printer
from spoolwarden.plugins.print_management import dispatch_ports as ports


class Client:
    def __init__(self):
        self.settings = {"printer": {"kinematics": "corexy"}, "gcode_macro reviewed": {"gcode": "; reviewed"}}
        self.policy = {"job_queue": {"automatic_transition": False, "load_on_startup": False}}
        self.stats = {"state": "standby", "filename": ""}
        self.queue = []
        self.files = {}
        self.writes = []
        self.lose_ack = False

    def production_transport(self):
        return self

    def info(self):
        return {"software_version": "fixture-klipper/1"}

    def server_info(self):
        return {"moonraker_version": "fixture-moonraker/1"}

    def query(self, _objects):
        return {"configfile": {"settings": self.settings, "warnings": []}, "print_stats": self.stats.copy()}

    def server_config(self):
        return self.policy

    def _call(self, method, path, *, body=None):
        if (method, path) == ("GET", "/server/job_queue/status"):
            return {"queued_jobs": self.queue.copy()}
        self.writes.append(path)
        if path == "/printer/print/start":
            self.stats = {"state": "printing", "filename": body["filename"]}
        elif path == "/printer/print/pause":
            self.stats["state"] = "paused"
        elif path == "/printer/print/cancel":
            self.stats["state"] = "cancelled"
        else:
            raise AssertionError("unrecognized device operation")
        if self.lose_ack:
            raise TimeoutError("fixture")
        return "ok"

    def open(self, method, path, *, data=None, headers=None):
        if method == "GET":
            name = path.removeprefix("/server/files/gcodes/")
            if name not in self.files:
                raise HTTPError("", 404, "", {}, None)
            return io.BytesIO(self.files[name])
        from email.parser import BytesParser
        from email.policy import default

        assert (method, path) == ("POST", "/server/files/upload")
        body = b"".join(data)
        assert len(body) == int(headers["Content-Length"])
        doc = BytesParser(policy=default).parsebytes(
            b"Content-Type: "+headers["Content-Type"].encode()+b"\r\nMIME-Version: 1.0\r\n\r\n"+body)
        parts = {part.get_param("name", header="content-disposition"): part for part in doc.iter_parts()}
        name = parts["file"].get_filename()
        content = parts["file"].get_payload(decode=True)
        assert parts["root"].get_content() == "gcodes"
        assert parts["print"].get_content() == "false"
        assert hashlib.sha256(content).hexdigest() == parts["checksum"].get_content()
        self.writes.append("stage")
        self.files[name] = content
        response = io.BytesIO(json.dumps({"print_started": False, "print_queued": False,
            "item": {"root": "gcodes", "path": name, "size": len(content)}}).encode())
        response.status = 201
        return response


@pytest.fixture
def rig(monkeypatch):
    client = Client()
    attempt = UUID("d26cb316-02d0-442d-8621-8980182abfd5")
    artifact = b"; harmless reference\n"
    review = ports.DispatchReview(hashlib.sha256(artifact).hexdigest(), len(artifact), ports._configuration(client)[0], 1)
    family = object.__new__(KlipperFamily)
    monkeypatch.setattr(family, "_need", lambda printer: SimpleNamespace(client=client))
    dispatch = Printers(klipper=family)
    monkeypatch.setattr(dispatch, "family_of", lambda printer, *, missing: "klipper" if printer == "fixture" else missing)
    monkeypatch.setattr(ports.service, "require_capability", lambda capability, **kwargs: None)
    monkeypatch.setattr(ports, "_record_configuration", lambda printer, attempt_id, observed: True)
    monkeypatch.setattr(ports, "_open", lambda registered, *a, **kw: registered.open(*a, **kw))
    return dispatch, client, attempt, artifact, review


def test_unqualified_factory_refuses_before_any_device_lookup(rig, monkeypatch):
    dispatch, client, attempt, data, _ = rig
    port = dispatch.production_dispatch_port("fixture")
    monkeypatch.setattr(port._family, "_need", lambda _: pytest.fail("unqualified device lookup"))
    for action, args in ((port.stage, (attempt, io.BytesIO(data))), (port.start, (attempt,)),
                         (port.observe, (attempt,)), (port.pause, (attempt,)), (port.cancel, (attempt,))):
        with pytest.raises(ports.DispatchHeld, match="unqualified"):
            action(*args)
    assert dispatch.production_dispatch_port("unknown") is None
    assert client.writes == []


def test_verified_stage_and_scoped_controls(rig, monkeypatch):
    dispatch, client, attempt, data, review = rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port("fixture")
    assert port.stage(attempt, io.BytesIO(data))["state"] == "verified"
    assert port.stage(attempt, io.BytesIO(data))["artifact_digest"] == review.artifact_digest
    assert client.writes == ["stage"]
    assert client.stats["state"] == "standby" and client.queue == []
    assert port.start(attempt)["state"] == "acknowledged"
    assert port.observe(attempt)["state"] == "printing"
    assert port.pause(attempt)["state"] == "acknowledged"
    assert port.observe(attempt)["state"] == "paused"
    assert port.cancel(attempt)["state"] == "acknowledged"
    assert port.observe(attempt)["state"] == "cancelled"


@pytest.mark.parametrize("change", ["macro", "delay", "queue", "auto", "startup", "other", "tamper"])
def test_preflight_and_control_ownership(rig, monkeypatch, change):
    dispatch, client, attempt, data, review = rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port("fixture")
    port.stage(attempt, io.BytesIO(data))
    if change == "macro":
        client.settings["gcode_macro reviewed"]["gcode"] = "; changed override"
    elif change == "delay":
        client.settings["delayed_gcode existing"] = {}
    elif change == "queue":
        client.queue.append({"filename": "operator-owned.gcode"})
    elif change == "auto":
        client.policy["job_queue"]["automatic_transition"] = True
    elif change == "startup":
        client.policy["job_queue"]["load_on_startup"] = True
    elif change == "other":
        client.stats.update(state="printing", filename="operator-owned.gcode")
    else:
        client.files[next(iter(client.files))] = b"!" * len(data)
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    if change == "other":
        assert port.observe(attempt)["state"] == "unknown"
        with pytest.raises(ports.DispatchHeld):
            port.cancel(attempt)
    if change == "queue":
        assert client.queue == [{"filename": "operator-owned.gcode"}]
    assert client.writes == ["stage"]


def test_lost_ack_reconciles_by_owned_filename_without_resend(rig, monkeypatch):
    dispatch, client, attempt, data, review = rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port("fixture")
    port.stage(attempt, io.BytesIO(data))
    client.lose_ack = True
    with pytest.raises(ports.UncertainReceipt):
        port.start(attempt)
    assert port.observe(attempt)["state"] == "printing"
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    assert client.writes == ["stage", "/printer/print/start"]



def test_restart_preserves_operator_queue_and_delayed_action(rig, monkeypatch):
    dispatch, client, attempt, data, review = rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    first = dispatch.production_dispatch_port("fixture")
    first.stage(attempt, io.BytesIO(data))
    client.queue = [{"filename": "resident.gcode"}]
    client.settings["delayed_gcode local_startup"] = {"initial_duration": 2, "gcode": "; operator fixture"}
    restarted = Client()
    restarted.settings, restarted.queue, restarted.files = client.settings, client.queue, client.files
    monkeypatch.setattr(first._family, "_need", lambda _: SimpleNamespace(client=restarted))
    port = dispatch.production_dispatch_port("fixture")
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    assert restarted.queue == [{"filename": "resident.gcode"}]
    assert "delayed_gcode local_startup" in restarted.settings
    assert restarted.writes == []


def test_control_uses_latest_owned_run_after_store_check(rig, monkeypatch):
    dispatch, client, attempt, data, review = rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port("fixture")
    port.stage(attempt,io.BytesIO(data))
    port.start(attempt)

    def ownership_change(*_):
        client.stats["filename"] = "unrelated-fixture.gcode"
        return True

    monkeypatch.setattr(ports, "_record_configuration", ownership_change)
    with pytest.raises(ports.DispatchHeld):
        port.cancel(attempt)
    assert client.writes == ["stage", "/printer/print/start"]


class _BambuConn:
    def __init__(self, printer):
        self._printer = printer
        self.serial = printer.serial
        self.ip = printer.ip
        self.model = printer.model
        self.state = "connected"
        self._developer_mode_needed = False
        self.version_info = {"ota": "01.00.00.00"}
        self._report = {"gcode_state": "IDLE", "subtask_name": "", "gcode_file": ""}
        self.published = []
        self.commands = []
        self.next_publish_reply = {"result": "success"}
        self.next_command_result = {"ok": True, "reply": {"result": "success"}}

    def report(self):
        return dict(self._report)

    def publish(self, payload, timeout):
        del timeout
        self.published.append(payload)
        return self.next_publish_reply

    def command(self, action, timeout):
        del timeout
        self.commands.append(action)
        return self.next_command_result


class _BambuFtp:
    def __init__(self, files, uploads, *, cert_changed=False, tamper_readback=False):
        self._files = files
        self._uploads = uploads
        self._cert_changed = cert_changed
        self._tamper_readback = tamper_readback

    def __enter__(self):
        if self._cert_changed:
            raise tlspin.CertChanged("aa" * 32, "bb" * 32)
        return self

    def __exit__(self, *exc):
        return None

    def nlst(self, _path):
        return [f"/{name}" for name in self._files]

    def download(self, path, limit=None):
        data = self._files[path.lstrip("/")]
        if limit is not None and len(data) > limit:
            raise AssertionError("exceeded limit")
        return data

    def sha256(self, path, limit=None):
        data = self.download(path, limit)
        return hashlib.sha256(data).hexdigest(), len(data)

    def upload(self, path, data):
        data = data.read() if hasattr(data, "read") else data
        name = path.lstrip("/")
        self._uploads.append(name)
        self._files[name] = b"!" * len(data) if self._tamper_readback else data


@pytest.fixture
def bambu_rig(monkeypatch):
    printer = Printer(
        serial="01P00A000000001",
        name="Bambu Fixture",
        ip="192.0.2.50",
        access_code="12345678",
        model="H2D",
        family="bambu",
    )
    conn = _BambuConn(printer)
    manager = bambu_connection.Manager()
    manager._printers[printer.serial] = printer
    manager._conns[printer.serial] = conn
    attempt = UUID("a1b2c3d4-e5f6-4789-abcd-0123456789ef")
    artifact = b"PK\x03\x04bambu-3mf-fixture"
    cfg_digest, _ = ports._bambu_configuration(conn, printer)
    review = ports.DispatchReview(hashlib.sha256(artifact).hexdigest(), len(artifact), cfg_digest, 1)

    klipper_family = object.__new__(KlipperFamily)
    dispatch = Printers(bambu=manager, klipper=klipper_family)
    monkeypatch.setattr(
        dispatch,
        "family_of",
        lambda pid, *, missing: "bambu" if pid == printer.serial else missing,
    )
    monkeypatch.setattr(ports.service, "require_capability", lambda capability, **kwargs: None)
    monkeypatch.setattr(ports, "_record_configuration", lambda pid, aid, observed: True)

    files = {}
    uploads = []
    ftp_opts = {"cert_changed": False, "tamper_readback": False}

    def ftps_factory(_printer):
        return _BambuFtp(
            files,
            uploads,
            cert_changed=ftp_opts["cert_changed"],
            tamper_readback=ftp_opts["tamper_readback"],
        )

    return dispatch, manager, conn, printer, attempt, artifact, review, files, uploads, ftp_opts, ftps_factory


def test_bambu_unqualified_refusal_and_routing(bambu_rig, monkeypatch):
    dispatch, manager, _conn, printer, attempt, data, _review, *_ = bambu_rig
    port = dispatch.production_dispatch_port(printer.serial)
    assert isinstance(port, ports.BambuDispatchPort)
    assert port.guard_client is None
    assert dispatch.production_dispatch_port("unknown") is None
    monkeypatch.setattr(manager, "_dispatch_connection", lambda _pid: pytest.fail("unqualified device lookup"))
    for action, args in (
        (port.stage, (attempt, io.BytesIO(data))),
        (port.start, (attempt,)),
        (port.observe, (attempt,)),
        (port.pause, (attempt,)),
        (port.resume, (attempt,)),
        (port.cancel, (attempt,)),
    ):
        with pytest.raises(ports.DispatchHeld, match="unqualified"):
            action(*args)


def test_bambu_ftps_stage_idempotency_and_tamper(bambu_rig, monkeypatch):
    dispatch, _manager, _conn, printer, attempt, data, review, files, uploads, ftp_opts, ftps_factory = bambu_rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port(printer.serial)
    port._ftps_factory = ftps_factory

    res1 = port.stage(attempt, io.BytesIO(data))
    res2 = port.stage(attempt, io.BytesIO(data))
    assert res1["state"] == "verified"
    assert res2["artifact_digest"] == review.artifact_digest
    assert len(uploads) == 1

    filename = ports._bambu_filename(attempt, review)
    files[filename] = b"X" * len(data)
    with pytest.raises(ports.DispatchHeld, match="different bytes"):
        port.stage(attempt, io.BytesIO(data))

    files.clear()
    ftp_opts["cert_changed"] = True
    with pytest.raises(ports.DispatchHeld, match="certificate changed"):
        port.stage(attempt, io.BytesIO(data))

    ftp_opts["cert_changed"] = False
    ftp_opts["tamper_readback"] = True
    with pytest.raises(ports.UncertainReceipt):
        port.stage(attempt, io.BytesIO(data))


def test_bambu_start_observe_controls_and_refusals(bambu_rig, monkeypatch):
    dispatch, _manager, conn, printer, attempt, data, review, _files, _uploads, _ftp_opts, ftps_factory = bambu_rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port(printer.serial)
    port._ftps_factory = ftps_factory
    filename = ports._bambu_filename(attempt, review)

    assert port.stage(attempt, io.BytesIO(data))["state"] == "verified"
    assert port.start(attempt)["state"] == "acknowledged"
    assert len(conn.published) == 1
    cmd = conn.published[0]["print"]
    assert cmd["command"] == "project_file"
    assert cmd["url"] == f"ftp:///{filename}"
    assert cmd["subtask_name"] == filename

    conn._report = {"gcode_state": "RUNNING", "subtask_name": filename}
    assert port.observe(attempt)["state"] == "printing"
    assert port.pause(attempt)["state"] == "acknowledged"
    conn._report = {"gcode_state": "PAUSE", "subtask_name": filename}
    assert port.observe(attempt)["state"] == "paused"
    assert port.resume(attempt)["state"] == "acknowledged"
    conn._report = {"gcode_state": "RUNNING", "subtask_name": filename}
    assert port.cancel(attempt)["state"] == "acknowledged"
    assert conn.commands == ["pause", "resume", "stop"]

    conn._report = {"gcode_state": "FINISH", "subtask_name": filename}
    assert port.observe(attempt)["state"] == "complete"
    conn._report = {"gcode_state": "FAILED", "subtask_name": filename}
    assert port.observe(attempt)["state"] == "cancelled"

    conn._report = {"gcode_state": "RUNNING", "subtask_name": "other-job.gcode.3mf"}
    assert port.observe(attempt)["state"] == "unknown"
    with pytest.raises(ports.DispatchHeld, match="ownership"):
        port.pause(attempt)
    with pytest.raises(ports.DispatchHeld, match="ownership"):
        port.cancel(attempt)

    conn._report = {"gcode_state": "IDLE", "subtask_name": ""}
    conn.next_publish_reply = {"result": "fail", "err_code": 84033543, "reason": "mqtt message verify failed"}
    with pytest.raises(ports.DispatchHeld, match="developer mode"):
        port.start(attempt)

    conn._developer_mode_needed = True
    with pytest.raises(ports.DispatchHeld, match="developer mode"):
        port.start(attempt)
    conn._developer_mode_needed = False

    conn.version_info = {"ota": "02.00.00.00"}
    with pytest.raises(ports.DispatchHeld, match="configuration changed"):
        port.start(attempt)


class _StreamingBambuFtp(_BambuFtp):
    """Fake printer storage that refuses whole-file reads and notes what the upload was handed."""

    seen_uploads = []  # kinds of object handed to upload()

    def download(self, path, limit=None):
        pytest.fail("the staged copy must be hashed in chunks, not downloaded whole")

    def sha256(self, path, limit=None):
        data = self._files[path.lstrip("/")]
        if limit is not None and len(data) > limit:
            raise AssertionError("exceeded limit")
        return hashlib.sha256(data).hexdigest(), len(data)

    def upload(self, path, data):
        type(self).seen_uploads.append("stream" if hasattr(data, "read") else "bytes")
        super().upload(path, data.read() if hasattr(data, "read") else data)


def test_x0125_stage_streams_the_artifact_and_hashes_the_copy_in_chunks(bambu_rig, monkeypatch):
    dispatch, _manager, _conn, printer, attempt, data, review, files, _uploads, _opts, _factory = bambu_rig
    monkeypatch.setattr(ports, "_authorize_dispatch", lambda *args: review)
    port = dispatch.production_dispatch_port(printer.serial)
    _StreamingBambuFtp.seen_uploads = []
    port._ftps_factory = lambda _printer: _StreamingBambuFtp(files, [])
    assert port.stage(attempt, io.BytesIO(data))["state"] == "verified"
    assert _StreamingBambuFtp.seen_uploads == ["stream"]
    assert port.stage(attempt, io.BytesIO(data))["state"] == "verified"  # the second pass only hashes the copy
