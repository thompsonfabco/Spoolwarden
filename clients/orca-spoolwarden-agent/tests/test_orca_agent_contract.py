"""Contract tests for the standalone Orca Spoolwarden agent (AT-045, AT-050, AT-051, AT-058..AT-064)."""
from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import socket
import ssl
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orca_spoolwarden_agent import (
    AGENT_ID,
    ERR_APPROVAL_HELD,
    ERR_OK,
    ERR_PERMISSION_DENIED,
    ERR_UNSUPPORTED_CONTROL,
    ERR_UNSUPPORTED_GCODE,
    SpoolwardenHttpClient,
    SpoolwardenOrcaAgent,
    WssStatusStream,
    clear_stale_state,
    map_gateway_status,
    register_agent,
    validate_credential,
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 WebSocket accept GUID


def _make_ca_and_leaf(
    dest: Path,
    *,
    name: str,
    san_dns: str = "localhost",
    days_offset: int = 0,
    days_valid: int = 30,
) -> tuple[Path, Path, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{name}-ca")])
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, san_dns)])
    san = [x509.DNSName(san_dns), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + datetime.timedelta(days=days_offset - 1))
        .not_valid_after(now + datetime.timedelta(days=days_offset + days_valid))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = dest / f"{name}_ca.pem"
    cert_pem = dest / f"{name}_leaf.pem"
    key_pem = dest / f"{name}_leaf.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_pem, cert_pem, key_pem


class _AgentMockHandler(BaseHTTPRequestHandler):
    """Mock Hub HTTPS handler for Orca agent contract tests."""

    def log_message(self, *args):
        return None

    def do_GET(self):
        self.server.requests.append(("GET", self.path))
        if self.path == "/api/production/v1/gateway/endpoints":
            self._send_json(200, {"endpoints": [{"id": "ep-a"}, {"id": "ep-b"}]})      # the Hub names the key "id"
            return
        if self.path.endswith("/status"):
            ep_id = self.path.split("/")[-2]   # the segment before /status (index 5 was "endpoints")
            self._send_json(200, self.server.status_by_endpoint.get(ep_id, {"state": "offline", "stale": True}))
            return
        if self.path.endswith("/camera"):
            self._send_json(200, {"stream": "ok"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) if n else b"{}")
        self.server.requests.append(("POST", self.path))
        if self.path.endswith("/submit"):
            if self.server.next_submit_response is not None:
                status, payload = self.server.next_submit_response
                self.server.next_submit_response = None
                self._send_json(status, payload)
                return
            if self.server.hold_next_submit:
                self._send_json(200, {"outcome": "held", "approval_required": True, "job_id": "job-held-1"})
                return
            self._send_json(201, {"outcome": "created", "job_id": "job-ok-1"})
            return
        if self.path.endswith("/commands"):
            self.server.commands.append(body)
            if (self.server.require_resume_circuit and body.get("action") == "resume"
                    and (body.get("circuit_id") is None or body.get("circuit_revision") is None)):
                self._send_json(422, {"error": "circuit_required"})
                return
            self._send_json(202, {"outcome": "queued"})
            return
        if self.path.endswith("/camera"):
            self._send_json(201, {"ticket": "fkcam_test_ticket_1", "endpoint_id": "ep-a"})
            return
        self._send_json(404, {"error": "not_found"})

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()


class _AgentMockHub(ThreadingHTTPServer):
    """TLS-enabled mock Hub HTTP server."""

    def __init__(self, cert_pem: Path, key_pem: Path):
        self.requests: list[tuple[str, str]] = []
        self.commands: list[dict] = []
        self.require_resume_circuit = True  # set false only to simulate older Hubs that queued a resume
        self.status_by_endpoint: dict[str, dict] = {}
        self.hold_next_submit: bool = False
        self.next_submit_response: tuple[int, dict] | None = None
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(str(cert_pem), str(key_pem))
        super().__init__(("127.0.0.1", 0), _AgentMockHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    def finish_request(self, request, client_address):
        try:
            tls = self.ssl_ctx.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError):
            request.close()
            return
        self.RequestHandlerClass(tls, client_address, self)

    def __enter__(self) -> "_AgentMockHub":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self.shutdown()
        self.server_close()


class _WssMockServer:
    """Minimal TLS WebSocket server sending one JSON snapshot frame."""

    def __init__(
        self,
        cert_pem: Path,
        key_pem: Path,
        payload: dict,
        *,
        bad_accept: bool = False,
        bad_status: str | None = None,
        mask_server_frame: bool = False,
    ):
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(str(cert_pem), str(key_pem))
        self.payload = payload
        self.bad_accept = bad_accept
        self.bad_status = bad_status
        self.mask_server_frame = mask_server_frame
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            try:
                tls = self.ssl_ctx.wrap_socket(conn, server_side=True)
                req = tls.recv(4096).decode("latin-1", "replace")
                key_line = [ln for ln in req.split("\r\n") if ln.lower().startswith("sec-websocket-key:")]
                ws_key = key_line[0].split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
                if self.bad_accept:
                    accept = "invalid-accept-value"
                status_line = self.bad_status or "HTTP/1.1 101 Switching Protocols"
                tls.sendall(
                    (
                        f"{status_line}\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                data = json.dumps(self.payload).encode("utf-8")
                if self.mask_server_frame:
                    mask = b"\x12\x34\x56\x78"
                    masked_data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                    header = (
                        bytes([0x81, 0x80 | len(data)])
                        if len(data) < 126
                        else struct.pack("!BBH", 0x81, 0x80 | 126, len(data))
                    )
                    tls.sendall(header + mask + masked_data)
                else:
                    header = bytes([0x81, len(data)]) if len(data) < 126 else struct.pack("!BBH", 0x81, 126, len(data))
                    tls.sendall(header + data)
                tls.close()
            except (OSError, ssl.SSLError, IndexError):
                conn.close()

    def __enter__(self) -> "_WssMockServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._stop = True
        self._sock.close()


def test_at058_strict_tls_http_and_wss_negative_and_positive(tmp_path: Path) -> None:
    """AT-058: Wrong-host, expired, and untrusted-CA certs fail on both HTTPS and WSS; trusted CA succeeds."""
    ca_good, cert_good, key_good = _make_ca_and_leaf(tmp_path / "good", name="good", san_dns="localhost")
    _, cert_bad_host, key_bad_host = _make_ca_and_leaf(tmp_path / "badhost", name="badhost", san_dns="wrong.local")
    ca_exp, cert_exp, key_exp = _make_ca_and_leaf(
        tmp_path / "expired", name="expired", san_dns="localhost", days_offset=-40, days_valid=10
    )
    _, cert_untrusted, key_untrusted = _make_ca_and_leaf(tmp_path / "untrusted", name="untrusted", san_dns="localhost")

    # Positive HTTPS + WSS with trusted CA
    with _AgentMockHub(cert_good, key_good) as hub:
        client = SpoolwardenHttpClient(f"https://localhost:{hub.port}", "fka_agent_valid_token", ca_file=ca_good)
        assert [e["id"] for e in client.list_endpoints()] == ["ep-a", "ep-b"]

    with _WssMockServer(cert_good, key_good, {"state": "printing", "progress_percent": 42}) as wss:
        stream = WssStatusStream(f"wss://localhost:{wss.port}/ws", "fka_agent_valid_token", ca_file=ca_good)
        stream.connect()
        msg = stream.recv_json()
        stream.close()
        assert msg == {"state": "printing", "progress_percent": 42}

    # Negative HTTPS + WSS: wrong host, expired, untrusted CA, and insecure schemes
    with _AgentMockHub(cert_bad_host, key_bad_host) as hub_bh:
        c_bh = SpoolwardenHttpClient(f"https://localhost:{hub_bh.port}", "fka_agent_valid_token", ca_file=ca_good)
        with pytest.raises(ssl.SSLError):
            c_bh.list_endpoints()

    with _AgentMockHub(cert_exp, key_exp) as hub_exp:
        c_exp = SpoolwardenHttpClient(f"https://localhost:{hub_exp.port}", "fka_agent_valid_token", ca_file=ca_exp)
        with pytest.raises(ssl.SSLError):
            c_exp.list_endpoints()

    with _AgentMockHub(cert_untrusted, key_untrusted) as hub_un:
        c_un = SpoolwardenHttpClient(f"https://localhost:{hub_un.port}", "fka_agent_valid_token", ca_file=ca_good)
        with pytest.raises(ssl.SSLError):
            c_un.list_endpoints()

    with _WssMockServer(cert_untrusted, key_untrusted, {"state": "idle"}) as wss_un:
        s_un = WssStatusStream(f"wss://localhost:{wss_un.port}/ws", "fka_agent_valid_token", ca_file=ca_good)
        with pytest.raises(ssl.SSLError):
            s_un.connect()

    with pytest.raises(ValueError):
        SpoolwardenHttpClient("http://localhost:8080", "fka_agent_valid_token")
    with pytest.raises(ValueError):
        WssStatusStream("ws://localhost:8080/ws", "fka_agent_valid_token")


def test_at059_and_unique_agent_id_collision(tmp_path: Path) -> None:
    """AT-059: Rejects 8-digit placeholder passwords and enforces unique AGENT_ID registration."""
    for bad in ("12345678", "00000000", ""):
        with pytest.raises(ValueError):
            validate_credential(bad)
    ca_good, cert_good, key_good = _make_ca_and_leaf(tmp_path, name="reg")
    with _AgentMockHub(cert_good, key_good) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca_good)
        try:
            reg = {}
            register_agent(reg, agent)
            assert AGENT_ID in reg
            with pytest.raises(ValueError):
                register_agent(reg, agent)
        finally:
            agent.shutdown()


def test_at050_at060_endpoint_isolation_generation_and_detach(tmp_path: Path) -> None:
    """AT-050 & AT-060: Unique per-endpoint origins, generation_id guards stale callbacks, detach with None."""
    ca_good, cert_good, key_good = _make_ca_and_leaf(tmp_path, name="ep")
    with _AgentMockHub(cert_good, key_good) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca_good)
        try:
            assert agent.endpoint_origin("ep-a") != agent.endpoint_origin("ep-b")
            seen_a: list[dict] = []
            seen_b: list[dict] = []
            gen_a = agent.select_endpoint("ep-a", callback=seen_a.append)
            gen_b = agent.select_endpoint("ep-b", callback=seen_b.append)
            assert gen_b > gen_a

            # Stale snapshot for gen_a must be dropped without invoking seen_a or polluting ep-b
            agent.handle_status_snapshot(gen_a, "ep-a", {"state": "printing", "progress_percent": 99})
            assert seen_a == []
            assert seen_b == []

            # Valid snapshot for gen_b updates ep-b
            agent.handle_status_snapshot(gen_b, "ep-b", {"state": "printing", "progress_percent": 55})
            assert len(seen_b) == 1
            assert seen_b[0]["print"]["mc_percent"] == 55

            # Detach clears callback (None) and bumps generation; late updates do nothing
            agent.detach()
            assert agent.last_envelope["print"]["gcode_state"] == "OFFLINE"
            agent.handle_status_snapshot(gen_b, "ep-b", {"state": "printing", "progress_percent": 80})
            assert len(seen_b) == 1
        finally:
            agent.shutdown()


def test_at045_at063_status_mapping_and_stale_clearing() -> None:
    """AT-045 & AT-063: Maps gateway-status.json to native print envelope and clears stale state."""
    env = map_gateway_status({
        "state": "printing",
        "progress_percent": 67,
        "remaining_seconds": 420,
        "nozzle_temp": 215.5,
        "nozzle_target_temp": 220.0,
        "bed_temp": 60.0,
        "bed_target_temp": 60.0,
        "job_name": "bracket.gcode",
    })
    assert env["print"]["gcode_state"] == "RUNNING"
    assert env["print"]["mc_percent"] == 67
    assert env["print"]["nozzle_temper"] == 215.5
    assert env["print"]["subtask_name"] == "bracket.gcode"

    stale = map_gateway_status({"state": "printing", "stale": True})
    assert stale["print"]["gcode_state"] == "OFFLINE"
    assert stale["print"]["mc_percent"] == 0
    assert clear_stale_state()["print"]["spoolwarden_available"] is False


# The temperatures and heater targets of Orca's print envelope
TEMPERATURE_KEYS = ("nozzle_temper", "nozzle_target_temper", "bed_temper", "bed_target_temper", "chamber_temper")


def test_a_stale_frame_passes_on_the_temperatures_the_hub_still_knows() -> None:
    temps = {"nozzle": 212, "nozzle_target": 230, "bed": 61, "bed_target": 0, "chamber": None}
    frame = {"printer_state": "unknown", "stale": True, "connection_state": "stale", "temperatures_c": temps}
    env = map_gateway_status(frame)["print"]
    assert env["gcode_state"] == "OFFLINE" and env["spoolwarden_available"] is False
    assert [env[key] for key in TEMPERATURE_KEYS] == [212.0, 230.0, 61.0, 0.0, None]
    for lost in ({"available": False}, {"connection_state": "offline"}, {"connection_state": "disconnected"}):
        env = map_gateway_status({**frame, **lost})["print"]
        assert all(env[key] is None for key in TEMPERATURE_KEYS), lost


@pytest.mark.parametrize("temps", [{"nozzle": 212, "bed": 61, "nozzle_target": None, "bed_target": None}, {}],
                         ids=["null", "absent"])
def test_an_unknown_target_of_a_live_frame_stays_unknown(temps) -> None:
    env = map_gateway_status({"printer_state": "printing", "connection_state": "connected", "temperatures_c": temps})["print"]
    assert env["gcode_state"] == "RUNNING"
    assert env["nozzle_target_temper"] is None and env["bed_target_temper"] is None


@pytest.mark.parametrize("frame", [
    {"state": "printing", "stale": True, "temperatures_c": {"nozzle": None, "nozzle_target": None, "bed_target": None}},
    {"state": "printing", "available": False},
    {"state": "printing", "connection_state": "offline"},
    None,
], ids=["stale", "unavailable", "offline", "no-frame"])
def test_heater_targets_of_a_stale_frame_are_unknown_not_off(frame) -> None:
    env = map_gateway_status(frame)["print"]
    assert env["gcode_state"] == "OFFLINE"
    assert all(env[key] is None for key in TEMPERATURE_KEYS)
    off = map_gateway_status({"state": "idle", "nozzle_target_temp": 0, "bed_target_temp": 0})["print"]
    assert off["nozzle_target_temper"] == off["bed_target_temper"] == 0.0   # a heater known to be off stays 0


# The other readings of Orca's print envelope
PROGRESS_KEYS = ("mc_percent", "mc_remaining_time")


@pytest.mark.parametrize("frame", [
    {"printer_state": "unknown", "connection_state": "unknown", "stale": False, "progress_percent": None,
     "eta_seconds": None, "temperatures_c": dict.fromkeys(("nozzle", "bed", "chamber", "nozzle_target", "bed_target"))},
    {"connection_state": "unknown"},
    {"printer_state": "printing", "connection_state": "connected", "progress_percent": None, "eta_seconds": None,
     "temperatures_c": {"nozzle": None, "bed": None, "chamber": None}},
    {"printer_state": "idle", "connection_state": "connected"},
    {"printer_state": "printing", "connection_state": "connected", "progress_percent": "?", "eta_seconds": float("inf"),
     "temperatures_c": {"nozzle": float("nan"), "bed": True, "chamber": "warm"}},
], ids=["unknown-connection", "unknown-connection-empty", "live-null", "live-absent", "live-no-number"])
def test_a_reading_that_the_hub_does_not_know_is_null_and_never_0(frame) -> None:
    env = map_gateway_status(frame)["print"]
    assert {key: env[key] for key in TEMPERATURE_KEYS + PROGRESS_KEYS} == dict.fromkeys(TEMPERATURE_KEYS + PROGRESS_KEYS)
    json.dumps(env, allow_nan=False)


def test_a_reading_that_is_known_to_be_0_stays_0() -> None:
    temps = dict.fromkeys(("nozzle", "bed", "chamber", "nozzle_target", "bed_target"), 0)
    env = map_gateway_status({"printer_state": "idle", "connection_state": "connected", "progress_percent": 0,
                              "eta_seconds": 0, "temperatures_c": temps})["print"]
    assert all(env[key] == 0 and env[key] is not None for key in TEMPERATURE_KEYS + PROGRESS_KEYS)


@pytest.mark.parametrize("states,percents,expected", [
    (["finished", "printing", "printing", "printing"], [100, None, None, 3], [100, 0, 0, 3]),
    (["finished", "preparing", "printing", "paused", "printing"], [100, None, None, None, 7], [100, 0, 0, 0, 7]),
    (["failed", "idle", "printing"], [60, None, None], [60, None, 0]),
    (["finished", "unknown", "printing"], [100, None, None], [100, None, 0]),
    (["preparing", "printing"], [None, None], [0, 0]),
    (["printing", "printing", "paused", "printing"], [40, None, None, 41], [40, None, None, 41]),
    (["printing", "unknown", "printing"], [40, None, None], [40, None, None]),
    (["finished", "printing", "printing"], [100, 5, None], [100, 5, None]),
    (["printing"], [None], [None]),
], ids=["new", "prepared", "after-idle", "after-unknown", "first-seen-preparing", "lost-in-a-print", "lost-over-unknown",
        "lost-after-a-reading", "first-seen-printing"])
def test_a_new_print_starts_at_0_and_a_lost_reading_stays_null(states, percents, expected) -> None:
    agent = SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")
    shown: list = []
    try:
        gen = agent.select_endpoint("ep-a", callback=lambda env: shown.append(env["print"]["mc_percent"]))
        for state, percent in zip(states, percents, strict=True):
            agent.handle_status_snapshot(gen, "ep-a", {"printer_state": state, "connection_state": "connected",
                                                       "progress_percent": percent})
            assert agent.last_envelope["print"]["mc_percent"] == shown[-1]
    finally:
        agent.shutdown()
    assert shown == expected


def test_the_end_of_a_print_counts_for_its_own_printer_only() -> None:
    agent = SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")
    frame = {"printer_state": "printing", "connection_state": "connected", "progress_percent": None}
    try:
        agent.handle_status_snapshot(agent.select_endpoint("ep-a"), "ep-a", {**frame, "printer_state": "finished"})
        agent.handle_status_snapshot(agent.select_endpoint("ep-b"), "ep-b", frame)
        assert agent.last_envelope["print"]["mc_percent"] is None
        agent.handle_status_snapshot(agent.select_endpoint("ep-a"), "ep-a", frame)
        assert agent.last_envelope["print"]["mc_percent"] == 0
    finally:
        agent.shutdown()


def test_at051_at061_at062_at064_probe_held_start_gcode_and_permissions(tmp_path: Path) -> None:
    """AT-051, AT-061, AT-062, AT-064: verify_job no-op, held start != 0, raw G-code -7010/-7020, permission flow."""
    ca_good, cert_good, key_good = _make_ca_and_leaf(tmp_path, name="ops")
    with _AgentMockHub(cert_good, key_good) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca_good)
        try:
            agent.select_endpoint("ep-a", callback=None)
            # AT-064: verify_job with callback=None creates zero Hub requests
            assert agent.verify_job({"file": "part.3mf"}, callback=None) == ERR_OK
            assert hub.requests == []

            # AT-051: upload cancel distinct from physical cancel
            up_res = agent.cancel_upload("up-123")
            assert up_res["canceled"] is True
            assert up_res["printer_canceled"] is False
            assert hub.commands == []

            # AT-064: held start never returns 0
            hub.hold_next_submit = True
            rc_held, _ = agent.start_print("ep-a", {"artifact_id": "art-1"})
            assert rc_held == ERR_APPROVAL_HELD
            assert rc_held != 0

            # AT-062: raw motion/heating/G-code methods return -7010 / -7020 with zero Hub I/O
            before_reqs = len(hub.requests)
            assert agent.send_gcode("G28") == ERR_UNSUPPORTED_GCODE
            assert agent.move_axis("X", 10.0) == ERR_UNSUPPORTED_CONTROL
            assert agent.set_nozzle_temp(220.0) == ERR_UNSUPPORTED_CONTROL
            assert agent.set_bed_temp(60.0) == ERR_UNSUPPORTED_CONTROL
            assert agent.set_fan_speed(100) == ERR_UNSUPPORTED_CONTROL
            assert len(hub.requests) == before_reqs

            # AT-061: permission denial & reinstall state machine
            agent.on_permission_denied()
            assert agent.permission_state == "denied"
            assert agent.verify_job() == ERR_PERMISSION_DENIED
            agent.on_reinstall()
            assert agent.permission_state == "reinstall_required"
            agent.re_enroll("fka_new_reenrolled_token")
            assert agent.permission_state == "granted"
            agent.select_endpoint("ep-a")
            assert agent.verify_job() == ERR_OK
        finally:
            agent.shutdown()


def test_stage3_quarantine_statusbroker_wss_accept_and_reinstall_clears_client(tmp_path: Path) -> None:
    """Verify QuarantineReceipt->ERR_APPROVAL_HELD, StatusBroker keys, WSS Sec-WebSocket-Accept, and on_reinstall."""
    ca_good, cert_good, key_good = _make_ca_and_leaf(tmp_path / "s3", name="s3", san_dns="localhost")

    # 1. Real StatusBroker snapshot mapping
    broker_env = map_gateway_status({
        "schema_version": 1,
        "stale": False,
        "connection_state": "connected",
        "printer_state": "printing",
        "progress_percent": 50,
        "eta_seconds": 900,
        "temperatures_c": {"nozzle": 212.5, "bed": 61.0, "chamber": 34.0},
    })
    assert broker_env["print"]["gcode_state"] == "RUNNING"
    assert broker_env["print"]["spoolwarden_available"] is True
    assert broker_env["print"]["nozzle_temper"] == 212.5
    assert broker_env["print"]["bed_temper"] == 61.0
    assert broker_env["print"]["chamber_temper"] == 34.0
    assert broker_env["print"]["mc_remaining_time"] == 15  # 900 s in minutes (RTA-X0147)

    # 2. WSS Sec-WebSocket-Accept validation, exact 101 check, masked server frame, and max_frame_bytes cap
    with _WssMockServer(cert_good, key_good, {"state": "idle"}, bad_accept=True) as wss_bad:
        s_bad = WssStatusStream(f"wss://localhost:{wss_bad.port}/ws", "fka_agent_valid_token", ca_file=ca_good)
        with pytest.raises(ConnectionError, match="Sec-WebSocket-Accept"):
            s_bad.connect()

    with _WssMockServer(cert_good, key_good, {"state": "idle"}, bad_status="HTTP/1.1 200 1010 OK") as wss_200:
        s_200 = WssStatusStream(f"wss://localhost:{wss_200.port}/ws", "fka_agent_valid_token", ca_file=ca_good)
        with pytest.raises(ConnectionError, match="rejected"):
            s_200.connect()

    with _WssMockServer(cert_good, key_good, {"printer_state": "printing"}, mask_server_frame=True) as wss_masked:
        s_masked = WssStatusStream(f"wss://localhost:{wss_masked.port}/ws", "fka_agent_valid_token", ca_file=ca_good)
        s_masked.connect()
        assert s_masked.recv_json() == {"printer_state": "printing"}
        s_masked.close()

    with _WssMockServer(cert_good, key_good, {"printer_state": "printing", "pad": "x" * 100}) as wss_big:
        s_big = WssStatusStream(
            f"wss://localhost:{wss_big.port}/ws", "fka_agent_valid_token", ca_file=ca_good, max_frame_bytes=16
        )
        s_big.connect()
        with pytest.raises(ValueError, match="max size"):
            s_big.recv_json()
        s_big.close()

    # 3. QuarantineReceipt, awaiting_approval, non-started outcomes, commands/camera, and on_reinstall()
    with _AgentMockHub(cert_good, key_good) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca_good)
        try:
            agent.select_endpoint("ep-a")
            for held_payload in (
                {"outcome": "quarantined", "quarantine_only": True, "artifact_id": "art-q"},
                {"outcome": "admitted", "state": "awaiting_approval", "job_id": "j-1"},
                {"outcome": "queued"},
            ):
                hub.next_submit_response = (202, held_payload)
                rc, _ = agent.start_print("ep-a", {"artifact_id": "art-q"})
                assert rc == ERR_APPROVAL_HELD

            hub.status_by_endpoint["ep-a"] = {"state": "printing", "attempt": {   # the attempt cancel reads (X0083)
                "attempt_id": "11111111-1111-1111-1111-111111111111", "attempt_revision": 2, "state": "running",
                "observation_id": "22222222-2222-2222-2222-222222222222"}}
            rc_cancel, _ = agent.cancel_print("ep-a", attempt_id="11111111-1111-1111-1111-111111111111",
                                              attempt_revision=2)
            assert rc_cancel == ERR_OK
            assert hub.commands[-1]["action"] == "cancel"
            assert hub.commands[-1]["attempt_id"] == "11111111-1111-1111-1111-111111111111"
            assert hub.commands[-1]["attempt_revision"] == 2
            assert "operation_key" in hub.commands[-1]

            ticket = agent._client.get_camera_ticket("ep-a")
            assert ticket["ticket"] == "fkcam_test_ticket_1"
            assert ("POST", "/api/production/v1/gateway/endpoints/ep-a/camera") in hub.requests
            stream_bytes = agent._client.get_camera_stream("ep-a", ticket=ticket["ticket"])
            assert b"stream" in stream_bytes

            agent.on_reinstall()
            assert agent._client is None
            rc_after, _ = agent.start_print("ep-a", {"artifact_id": "art-q"})
            assert rc_after == ERR_PERMISSION_DENIED
        finally:
            agent.shutdown()
