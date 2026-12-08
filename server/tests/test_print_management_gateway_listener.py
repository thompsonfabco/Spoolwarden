"""Tests for Stage 3 gateway listener, deny-default parser, mTLS, TLS, and AT-035/AT-046/AT-056/AT-058/AT-059."""
from __future__ import annotations

import asyncio
import json
import ssl
from types import SimpleNamespace
from uuid import uuid4

from spoolwarden.plugins.print_management import service
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
from spoolwarden.plugins.print_management.companion.identity import RateLimiter
from spoolwarden.plugins.print_management.gateway import listener
from spoolwarden.plugins.print_management.gateway.parser import (
    MAX_JSON_BYTES,
    MAX_UPLOAD_BYTES,
    ParserRejection,
    parse_json_rpc,
    parse_json_strict,
    parse_profile_request,
    validate_host_header,
)
from spoolwarden.plugins.print_management.gateway.protocols.base import ProtocolError
from spoolwarden.plugins.print_management.gateway.protocols.moonraker import MOONRAKER_SPEC
from spoolwarden.plugins.print_management.gateway.protocols.print_host import PRINT_HOST_SPEC

ENDPOINT_ID = str(uuid4())  # Test endpoint UUID.


def _proof(*, mtls: bool = True, kind: str = "service_account") -> PrincipalProof:
    return PrincipalProof(
        token_hash=b"a" * 32,
        principal_kind=kind,
        principal_id="sa_listener_1",
        owner_id="usr_owner1",
        client_ip="127.0.0.1",
        mtls_verified=mtls,
    )


def test_at035_status_only_client_and_host_sni_origin_denied_before_adapter():
    """AT-035: Status-only binding cannot submit/control; Host/SNI/Origin mismatches are denied."""
    called = []
    status_only_binding = {
        "allowed_operations": ["status"],
        "allowed_endpoints": [ENDPOINT_ID],
        "require_mtls": False,
        "max_requests_per_min": 60,
    }
    status, payload = listener.dispatch_native_request(
        profile_id="orca-host",
        method="POST",
        path="/api/files/local",
        body_bytes=b"G28\n",
        headers={"host": "gw.example.test", "x-file-name": "part.gcode"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta=status_only_binding,
        adapter_ctx={"store_upload": lambda **_kw: called.append("upstream")},
    )
    assert status == 403
    assert payload["error"] == "operation_not_allowed"
    assert called == []

    status_host, _ = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "evil.attacker.test"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta=status_only_binding,
    )
    assert status_host == 403

    status_sni, _ = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test"},
        sni_host="other.example.test",
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta=status_only_binding,
    )
    assert status_sni == 403

    status_origin, _ = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test", "origin": "https://evil.example"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta=status_only_binding,
    )
    assert status_origin == 403


def test_at046_deny_default_parser_rejects_routes_batches_ssrf_traversal_and_oversized():
    """AT-046: Parser rejects unknown routes, JSON-RPC batches, SSRF, traversal, and oversized/deep JSON."""
    for bad_path in ("/etc/passwd", "/api/../secret", "/api/%2e%2e/secret", "/api//version", "/api/unknown"):
        try:
            parse_profile_request(PRINT_HOST_SPEC, "GET", bad_path)
            raise AssertionError(f"Expected rejection for {bad_path}")
        except ParserRejection as exc:
            assert exc.status_code in (400, 404)

    # JSON-RPC batch array rejected
    try:
        parse_json_rpc(MOONRAKER_SPEC, json.dumps([{"jsonrpc": "2.0", "method": "server.info", "id": 1}]).encode())
        raise AssertionError("Expected batch rejection")
    except ParserRejection as exc:
        assert exc.status_code == 400

    # SSRF URLs rejected
    for ssrf_val in ("http://127.0.0.1:8080/admin", "mqtt://broker.local/topic", "file:///etc/passwd", "169.254.169.254"):
        try:
            parse_json_strict(json.dumps({"url": ssrf_val}).encode())
            raise AssertionError(f"Expected SSRF rejection for {ssrf_val}")
        except ParserRejection as exc:
            assert exc.status_code == 422

    # Oversized JSON rejected
    try:
        parse_json_strict(b'{"a":"' + (b"x" * MAX_JSON_BYTES) + b'"}')
        raise AssertionError("Expected oversized rejection")
    except ParserRejection as exc:
        assert exc.status_code == 413

    # Deep JSON (>16) rejected
    deep: dict = {"k": 1}
    for _ in range(20):
        deep = {"n": deep}
    try:
        parse_json_strict(json.dumps(deep).encode())
        raise AssertionError("Expected depth rejection")
    except ParserRejection as exc:
        assert exc.status_code == 413


def test_at056_mtls_required_profile_refuses_non_mtls_without_downgrade():
    """AT-056: Profile or binding requiring mTLS refuses non-mTLS client with 403 mtls_required."""
    status, payload = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test"},
        principal=_proof(mtls=False),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta={"allowed_operations": ["status"], "allowed_endpoints": [ENDPOINT_ID], "require_mtls": True},
    )
    assert status == 403
    assert payload["error"] == "mtls_required"


def test_at058_strict_tls_context_enforces_cert_and_hostname(tmp_path):
    """AT-058: Gateway TLS context builders enforce TLSv1.2+, CERT_REQUIRED, hostname check, and reject unverified modes."""
    import pytest

    client_ctx = listener.build_client_ssl_context()
    assert client_ctx.verify_mode == ssl.CERT_REQUIRED
    assert client_ctx.check_hostname is True
    assert client_ctx.minimum_version == ssl.TLSVersion.TLSv1_2

    with pytest.raises(ProtocolError) as exc:
        listener.build_gateway_ssl_context(
            certfile=str(tmp_path / "missing.crt"),
            keyfile=str(tmp_path / "missing.key"),
            tls_mode="unverified_rejected",
        )
    assert exc.value.status_code == 403
    assert exc.value.error_code == "insecure_tls_mode_rejected"

    status, payload = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test"},
        principal=_proof(mtls=False),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        profile_tls_mode="strict_mtls",
    )
    assert status == 403
    assert payload["error"] == "mtls_required"


def test_at059_placeholder_8digit_key_rejected_and_session_registry_revocation():
    """AT-059: 8-digit preset placeholder key rejected; SessionRegistry closes revoked sessions."""
    status, payload = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test", "x-api-key": "12345678"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
    )
    assert status == 401
    assert payload["error"] == "placeholder_credentials_rejected"

    closed = []
    reg = listener.SessionRegistry()
    reg.register(listener.ActiveSession("s1", "sa_1", ENDPOINT_ID, lambda: closed.append("s1")))
    reg.register(listener.ActiveSession("s2", "sa_2", ENDPOINT_ID, lambda: closed.append("s2")))
    assert reg.revoke_principal("sa_1") == 1
    assert closed == ["s1"]
    assert reg.active_count() == 1


def test_at098_handle_native_returns_404_when_disabled(monkeypatch):
    """AT-098: handle_native returns 404 not_found when native_slicer capability is disabled."""
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: False, raising=False)

    async def _body():
        return b""

    req = SimpleNamespace(
        state=SimpleNamespace(token="fka_tok", user={"id": "sa_1", "type": "service"}),
        path_params={"profile_id": "orca-host", "id": ENDPOINT_ID},
        method="GET",
        url=SimpleNamespace(path="/api/version", query=""),
        headers={"host": "gw.example.test"},
        body=_body,
    )
    resp = asyncio.run(listener.handle_native(req))
    assert resp.status_code == 404
    assert resp.body == b'{"error":"not_found"}'


def test_s3_parser_and_native_binding_hardening():
    """S3-#8 & S3-#3D: IPv6 Host, multi-pass traversal, ip:port SSRF, bool RPC id, upload cap, and binding checks."""
    import pytest

    assert validate_host_header("[::1]:8443", "[::1]") == "[::1]"
    with pytest.raises(ParserRejection):
        parse_profile_request(PRINT_HOST_SPEC, "GET", "/api/%252e%252e/secret")
    for ssrf_port in ("127.0.0.1:8080", "169.254.169.254:80", "[::1]:8080"):
        with pytest.raises(ParserRejection) as exc:
            parse_json_strict(json.dumps({"target": ssrf_port}).encode())
        assert exc.value.status_code == 422
    with pytest.raises(ParserRejection) as rpc_exc:
        parse_json_rpc(MOONRAKER_SPEC, b'{"jsonrpc":"2.0","id":true,"method":"server.info"}')
    assert rpc_exc.value.status_code == 400
    with pytest.raises(ParserRejection) as up_exc:
        parse_profile_request(
            PRINT_HOST_SPEC,
            "POST",
            "/api/files/local",
            body_bytes=b"x" * (MAX_UPLOAD_BYTES + 1),
        )
    assert up_exc.value.status_code == 413

    # Empty allowed_endpoints rejected for native_slicer
    st_empty, p_empty = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta={
            "client_kind": "native_slicer",
            "allowed_operations": ["status"],
            "allowed_endpoints": [],
            "enabled": True,
            "revoked_at": None,
        },
    )
    assert st_empty == 403
    assert p_empty["error"] == "endpoint_not_allowed"

    # Revoked binding rejected
    st_rev, p_rev = listener.dispatch_native_request(
        profile_id="orca-host",
        method="GET",
        path="/api/version",
        headers={"host": "gw.example.test"},
        principal=_proof(),
        endpoint_id=ENDPOINT_ID,
        allowed_host="gw.example.test",
        binding_meta={
            "client_kind": "native_slicer",
            "allowed_operations": ["status"],
            "allowed_endpoints": [ENDPOINT_ID],
            "enabled": False,
            "revoked_at": "2026-12-06T00:00:00Z",
        },
    )
    assert st_rev == 403
    assert p_rev["error"] == "binding_revoked"
