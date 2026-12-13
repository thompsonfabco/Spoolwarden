"""Strict-TLS HTTPS and WSS clients for the standalone Orca Spoolwarden agent."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import urllib.parse
import uuid
from pathlib import Path

from .tls import build_strict_ssl_context, validate_https_origin, validate_wss_url

ALLOWED_TYPED_COMMANDS = frozenset({"start", "pause", "resume", "cancel"})  # typed print control actions only
OBSERVED_COMMANDS = frozenset({"pause", "resume", "cancel"})  # actions the Hub admits only with an observation_id
USER_AGENT = "orca-spoolwarden-agent/0.1.0"  # HTTP/WSS client identifier sent to Hub
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 WebSocket Sec-WebSocket-Accept GUID
DEFAULT_MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB maximum WebSocket frame payload cap
DEFAULT_CAMERA_MAX_BYTES = 8 * 1024 * 1024  # 8 MiB bounded read cap for camera relay responses
MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # largest JSON answer _request reads from the Hub (RTA-X0267)
AUTH_REFUSED_403 = frozenset({"forbidden", "unauthorized"})  # 403 codes meaning the Hub refused this token


class AgentHttpError(Exception):
    """Raised when the Hub returns an HTTP error status."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class AgentAuthRefused(AgentHttpError, PermissionError):
    """The Hub refused this agent's token (401, or 403 forbidden/unauthorized): the agent's permission-denied and
    re-enrol path (RTA-X0176)."""


def _seg(endpoint_id: str) -> str:
    """`endpoint_id` as one escaped path segment: '/', '?', '#' and '..' cannot leave it (RTA-X0267)."""
    text = str(endpoint_id)
    if text in ("", ".", ".."):
        raise ValueError("invalid endpoint_id")
    return urllib.parse.quote(text, safe="")


class SpoolwardenHttpClient:
    """Strict-TLS HTTPS client for `/api/production/v1/gateway/` endpoints."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_file: str | Path | None = None,
        client_cert: str | Path | None = None,
        client_key: str | Path | None = None,
        timeout: float = 15.0,
    ):
        self.origin = validate_https_origin(base_url)
        parsed = urllib.parse.urlsplit(self.origin)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 443
        self._token = token
        self.timeout = timeout
        self._ssl_ctx = build_strict_ssl_context(
            ca_file=ca_file,
            client_cert=client_cert,
            client_key=client_key,
        )

    def __repr__(self) -> str:
        return f"SpoolwardenHttpClient({self.origin})"

    def _request(self, method: str, path: str, body: bytes | None = None, *, ctype: str | None = None) -> dict:
        conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self._ssl_ctx)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
            "Connection": "close",
            "User-Agent": USER_AGENT,
        }
        if ctype:
            headers["Content-Type"] = ctype
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            status = resp.status
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise AgentHttpError(status, "response_too_large", f"answer over {MAX_RESPONSE_BYTES} bytes")

        if status >= 400:
            code, msg = f"http_{status}", ""
            try:
                err_obj = json.loads(raw)
                if isinstance(err_obj, dict):
                    code = str(err_obj.get("error") or err_obj.get("code") or code)
                    msg = str(err_obj.get("message") or "")
            except ValueError:
                pass
            if status == 401 or (status == 403 and code in AUTH_REFUSED_403):
                raise AgentAuthRefused(status, code, msg)
            raise AgentHttpError(status, code, msg)

        if not raw:
            return {}
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise AgentHttpError(status, "bad_response", "expected JSON object")
        return parsed

    def list_endpoints(self) -> list[dict]:
        """List gateway endpoints visible to this scoped agent credential."""
        res = self._request("GET", "/api/production/v1/gateway/endpoints")
        items = res.get("endpoints")
        return list(items) if isinstance(items, list) else []

    def get_status(self, endpoint_id: str) -> dict:
        """Fetch normalized `gateway-status.json` snapshot for an endpoint."""
        return self._request("GET", f"/api/production/v1/gateway/endpoints/{_seg(endpoint_id)}/status")

    def submit_job(self, endpoint_id: str, payload: dict) -> dict:
        """Submit an artifact/job to a specific gateway endpoint."""
        return self._request(
            "POST",
            f"/api/production/v1/gateway/endpoints/{_seg(endpoint_id)}/submit",
            json.dumps(payload).encode("utf-8"),
            ctype="application/json",
        )

    def send_command(
        self,
        endpoint_id: str,
        action: str,
        *,
        attempt_id: str,
        attempt_revision: int,
        operation_key: str | None = None,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
        readiness_id: str | None = None,
        observation_id: str | None = None,
        confirm_intervention: bool | None = None,
        circuit_id: str | None = None,
        circuit_revision: int | None = None,
        config_revision: int | None = None,
    ) -> dict:
        """Send a typed control command (`start`, `pause`, `resume`, `cancel`) to the Hub, for the gateway attempt
        `attempt_id` at its current `attempt_revision`; both come from the Hub and are never made up here. Pause,
        resume and cancel also need `observation_id`, the attempt's run observation from the Hub's status."""
        if action not in ALLOWED_TYPED_COMMANDS:
            raise ValueError(f"unsupported command action {action!r}")
        try:
            attempt = str(uuid.UUID(str(attempt_id)))
        except ValueError:
            raise ValueError("attempt_id must be the gateway attempt's UUID") from None
        if type(attempt_revision) is not int or attempt_revision < 1:
            raise ValueError("attempt_revision must be the attempt's current revision (an integer from 1)")
        if action in OBSERVED_COMMANDS:   # the Hub refuses these without the run observation (RTA-X0083)
            try:
                observation_id = str(uuid.UUID(str(observation_id))) if observation_id is not None else None
            except ValueError:
                observation_id = None
            if observation_id is None:
                raise ValueError(f"{action} needs the observation_id of the attempt's run, from the Hub's status")
        payload: dict[str, object] = {
            "action": action,
            "attempt_id": attempt,
            "attempt_revision": attempt_revision,
            "operation_key": operation_key or operation_id or idempotency_key or str(uuid.uuid4()),
        }
        optional_fields: dict[str, object | None] = {
            "readiness_id": readiness_id,
            "observation_id": observation_id,
            "confirm_intervention": confirm_intervention,
            "circuit_id": circuit_id,
            "circuit_revision": circuit_revision,
            "config_revision": config_revision,
        }
        for field_name, field_val in optional_fields.items():
            if field_val is not None:
                payload[field_name] = field_val
        return self._request(
            "POST",
            f"/api/production/v1/gateway/endpoints/{_seg(endpoint_id)}/commands",
            json.dumps(payload).encode("utf-8"),
            ctype="application/json",
        )

    def get_camera_ticket(self, endpoint_id: str) -> dict:
        """Request a short-lived camera stream ticket via POST /camera."""
        return self._request(
            "POST",
            f"/api/production/v1/gateway/endpoints/{_seg(endpoint_id)}/camera",
            b"{}",
            ctype="application/json",
        )

    def get_camera_stream(
        self,
        endpoint_id: str,
        *,
        ticket: str | None = None,
        max_bytes: int = DEFAULT_CAMERA_MAX_BYTES,
    ) -> bytes:
        """Relay camera stream bytes via GET /camera using X-Media-Ticket when provided."""
        conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self._ssl_ctx)
        headers = {
            "Accept": "multipart/x-mixed-replace, */*",
            "Connection": "close",
            "User-Agent": USER_AGENT,
        }
        if ticket:
            headers["X-Media-Ticket"] = ticket
        else:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            conn.request("GET", f"/api/production/v1/gateway/endpoints/{_seg(endpoint_id)}/camera", headers=headers)
            resp = conn.getresponse()
            raw = resp.read(max_bytes)
            status = resp.status
        finally:
            conn.close()
        if status >= 400:
            raise AgentHttpError(status, f"http_{status}", "camera stream request failed")
        return raw


class WssStatusStream:
    """Minimal strict-TLS RFC 6455 WSS client for gateway status push."""

    def __init__(
        self,
        wss_url: str,
        token: str,
        *,
        ca_file: str | Path | None = None,
        client_cert: str | Path | None = None,
        client_key: str | Path | None = None,
        timeout: float = 10.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ):
        if max_frame_bytes <= 0:
            raise ValueError("max_frame_bytes must be positive")
        self.parsed = validate_wss_url(wss_url)
        self.host = self.parsed.hostname or ""
        self.port = self.parsed.port or 443
        self.path = self.parsed.path or "/"
        if self.parsed.query:
            self.path = f"{self.path}?{self.parsed.query}"
        self._token = token
        self.timeout = timeout
        self.max_frame_bytes = max_frame_bytes
        self._ssl_ctx = build_strict_ssl_context(
            ca_file=ca_file,
            client_cert=client_cert,
            client_key=client_key,
        )
        self._sock: ssl.SSLSocket | None = None
        self._rx_buf = bytearray()

    def connect(self) -> None:
        """Open a strict-TLS connection and complete the RFC 6455 WebSocket handshake."""
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            tls = self._ssl_ctx.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        host_hdr = f"[{self.host}]" if ":" in self.host else self.host
        if self.port != 443:
            host_hdr = f"{host_hdr}:{self.port}"
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {self._token}\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        ).encode("ascii")
        tls.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = tls.recv(4096)
            if not chunk:
                tls.close()
                raise ConnectionError("WSS handshake closed prematurely")
            buf += chunk
            if len(buf) > 16384:
                tls.close()
                raise ConnectionError("WSS handshake header too large")
        header_bytes, _, remainder = buf.partition(b"\r\n\r\n")
        header_lines = header_bytes.decode("latin-1", "replace").split("\r\n")
        status_parts = header_lines[0].split(" ", 2)
        if len(status_parts) < 2 or not status_parts[0].startswith("HTTP/1.") or status_parts[1] != "101":
            tls.close()
            raise ConnectionError(f"WSS handshake rejected: {header_lines[0]}")
        resp_headers: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" in line:
                hdr_name, hdr_val = line.split(":", 1)
                resp_headers[hdr_name.strip().lower()] = hdr_val.strip()
        if resp_headers.get("sec-websocket-accept") != expected_accept:
            tls.close()
            raise ConnectionError("WSS handshake Sec-WebSocket-Accept mismatch")
        self._rx_buf = bytearray(remainder)
        self._sock = tls

    def recv_json(self) -> dict | None:
        """Read one WebSocket text frame and decode JSON, or return None on close frame."""
        if self._sock is None:
            raise ConnectionError("WSS stream is not connected")
        hdr = self._recv_exact(2)
        if not hdr:
            return None
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > self.max_frame_bytes:
            raise ValueError(f"WSS frame exceeds max size ({length} > {self.max_frame_bytes})")
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked and payload:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:
            return None
        if opcode != 0x1:
            return {}
        return json.loads(payload.decode("utf-8"))

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        if self._rx_buf:
            take = min(n, len(self._rx_buf))
            out.extend(self._rx_buf[:take])
            del self._rx_buf[:take]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("WSS connection closed")
            out.extend(chunk)
        return bytes(out)

    def close(self) -> None:
        """Close the WSS socket cleanly."""
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
