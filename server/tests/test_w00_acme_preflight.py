"""HTTP-01 deployment checks with an in-memory CA and simulated port-80 forwarding."""
from __future__ import annotations

import asyncio
import io
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import setup_page
from spoolwarden.enterprise import acme_client as acme
from spoolwarden.enterprise import scheduler
from spoolwarden.helper import ops_certs
from spoolwarden.setup_console.enterprise import routes_certs


@pytest.mark.parametrize("route", ["direct", "proxy", "proxy-denied"])
def test_http01_uses_current_egress_route(monkeypatch, route):
    proxy = ("10.1.2.3", 3128) if route != "direct" else None
    monkeypatch.setattr(acme.egress, "current_proxy", lambda: proxy)
    resolve = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80))])
    monkeypatch.setattr(acme.egress, "getaddrinfo", resolve)
    sock = Mock()
    sock.recv.return_value = (b"HTTP/1.1 403 Forbidden\r\n\r\n" if route == "proxy-denied"
                              else b"HTTP/1.1 200 OK\r\n\r\n")
    sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nt.key")
    dial = Mock(return_value=sock)
    monkeypatch.setattr(socket, "create_connection", dial)

    if route == "proxy-denied":
        with pytest.raises(acme.AcmeError, match="HTTP-01"):
            acme._preflight_http01("one.test", "t", "t.key", allow_private_ip=False)
    else:
        acme._preflight_http01("one.test", "t", "t.key", allow_private_ip=False)

    dial.assert_called_once_with(proxy or ("8.8.8.8", 80), 5, None)
    sent = [call.args[0] for call in sock.sendall.call_args_list]
    if proxy:
        resolve.assert_not_called()
        assert sent.pop(0) == b"CONNECT one.test:80 HTTP/1.1\r\nHost: one.test:80\r\n\r\n"
    else:
        resolve.assert_called_once_with("one.test", 80, type=socket.SOCK_STREAM)
    if route == "proxy-denied":
        assert not sent
    else:
        request, = sent
        assert request.startswith(b"GET /.well-known/acme-challenge/t HTTP/1.1\r\n")
        assert b"\r\nHost: one.test\r\n" in request
        assert b"\r\nConnection: close\r\n" in request
    sock.close.assert_called_once()


@pytest.mark.parametrize("wire", [
    b"malformed\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nt.key",
    b"HTTP/1.1 200 OK\r\n\r\nt.key" + b"x" * 4096,
])
def test_http01_rejects_bad_or_inexact_response_and_bounds_read(monkeypatch, wire):
    stream = io.BytesIO(wire)
    read = Mock(wraps=stream.read)
    stream.read = read
    sock = Mock()
    sock.makefile.return_value = stream
    monkeypatch.setattr(acme.egress, "create_connection", Mock(return_value=sock))
    assert not acme.egress.check_http01("one.test", "8.8.8.8", "t", b"t.key")
    if wire.startswith(b"HTTP/"):
        read.assert_called_once_with(6)
    else:
        read.assert_not_called()
    assert stream.closed
    sock.close.assert_called_once()


def test_http01_never_reconnects_outside_egress(monkeypatch):
    monkeypatch.setattr(acme.egress, "create_connection", Mock(return_value=None))
    direct = Mock(side_effect=AssertionError("unexpected reconnect"))
    monkeypatch.setattr(socket, "create_connection", direct)
    assert not acme.egress.check_http01("one.test", "8.8.8.8", "t", b"t.key")
    direct.assert_not_called()


def forward_http(monkeypatch):
    page = setup_page.SetupPage(helper=AsyncMock(), hosts=lambda: {"hub.test"})
    hub = TestClient(Starlette(routes=page.routes()), base_url="https://hub.test:8710",
                     client=("127.0.0.1", 1234))
    edge = SimpleNamespace(modes={}, requests=[], ip="8.8.8.8", extra_ips=[])

    class Connection:
        def sendall(self, data):
            request = data.decode("ascii").split("\r\n")
            method, self.path, _ = request[0].split()
            assert method == "GET"
            assert self.path.startswith("/.well-known/acme-challenge/")
            host = next(h.split(": ", 1)[1] for h in request if h.lower().startswith("host:"))
            self.host = host.removesuffix(":80")
            edge.requests.append((self.host, self.path))
            mode = edge.modes.get(self.host, "forward")
            if mode == "tls-only":
                raise ConnectionRefusedError
            if mode == "timeout":
                raise TimeoutError

        def makefile(self, *args, **kwargs):
            mode = edge.modes.get(self.host, "forward")
            if mode == "missing":
                token = self.path.rsplit("/", 1)[1]
                assert acme.get_challenge(token)
                # The separate Hub process cannot see the helper's challenge map.
                with monkeypatch.context() as remote:
                    remote.setattr(acme, "get_challenge", lambda token: None)
                    response = hub.get(self.path)
                assert response.status_code == 404
            else:
                response = hub.get(self.path)
            status, body = response.status_code, response.content
            if mode == "wrong":
                body += b"-wrong"
            elif mode == "redirect":
                status = 302
            headers = f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n\r\n"
            return io.BytesIO(headers.encode() + body)

        def close(self):
            pass

    def connect(address, timeout, *args, **kwargs):
        assert address == (edge.ip, 80)
        assert 0 < timeout <= 30
        return Connection()

    monkeypatch.setattr(acme.egress, "via_proxy", lambda: False)
    monkeypatch.setattr(acme.egress, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in [edge.ip, *edge.extra_ips]])
    monkeypatch.setattr(acme.egress, "create_connection", connect)
    return edge


@pytest.fixture
def deployment(monkeypatch):
    edge = forward_http(monkeypatch)
    edge.domains = ["one.test", "two.test"]
    edge.actions = []
    edge.valid = set()
    edge.identifiers = [("dns", "one.test"), ("dns", "two.test")]
    edge.token = None
    edge.cfg = {"directory_url": "https://ca.test/directory", "domains": edge.domains}
    edge.policy = {"acme": edge.cfg, "toggles": {"acme_enabled": True}}
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(acme, "ensure_account_key", lambda url: key)
    monkeypatch.setattr(acme, "_store_account_key", Mock())
    monkeypatch.setattr(acme.secrets_store, "get_config_secret", lambda name: "")
    monkeypatch.setattr(acme.certs, "cert_info", lambda: {"days_left": 1})
    monkeypatch.setattr(acme.certs, "cert_upload", lambda *a, **kw: edge.actions.append("install"))
    monkeypatch.setattr(acme, "_fetch_nonce", lambda *a, **kw: "nonce")
    directory = {"newAccount": "account", "newOrder": "order", "newNonce": "nonce"}
    monkeypatch.setattr(acme, "_http_request", lambda *a, **kw: (200, {}, json.dumps(directory).encode()))

    def post(url, *args, **kwargs):
        headers = {}
        body = {}
        if url == "account":
            headers["location"] = "kid"
        elif url == "order":
            headers["location"] = "poll"
            urls = [f"authz/{i}" for i in range(len(edge.identifiers))]
            body = {"status": "pending", "authorizations": urls}
        elif url.startswith("authz/"):
            index = int(url.split("/")[1])
            kind, name = edge.identifiers[index]
            token = edge.token if index == 0 and edge.token else f"challenge_{index}"
            body = {"identifier": {"type": kind, "value": name},
                    "status": "valid" if name in edge.valid else "pending",
                    "challenges": [{"type": "http-01", "token": token, "url": f"trigger/{index}"}]}
        elif url.startswith("trigger/"):
            token = "challenge_" + url.split("/")[1]
            edge.actions.append(token)
            assert acme.get_challenge(token) == f"{token}.{acme._jwk_thumbprint(key)}"
        elif url == "poll":
            body = {"status": "ready", "finalize": "finalize"}
        elif url == "finalize":
            edge.actions.append(url)
            body = {"status": "valid", "certificate": "cert"}
        elif url == "cert":
            return 200, {}, b"test certificate", "nonce"
        else:
            pytest.fail(url)
        return 200, headers, json.dumps(body).encode(), "nonce"

    monkeypatch.setattr(acme, "_jws_post", post)
    yield edge
    if edge.token:
        assert acme.get_challenge(edge.token) is None
    for i in range(len(edge.identifiers)):
        assert acme.get_challenge(f"challenge_{i}") is None


@pytest.mark.parametrize("mode", ["tls-only", "timeout", "missing", "wrong", "redirect"])
def test_failed_second_domain_stops_entire_order(deployment, mode):
    deployment.modes["two.test"] = mode
    with pytest.raises(acme.AcmeError) as exc:
        acme.renew_if_needed(deployment.cfg)
    message = str(exc.value).lower()
    for word in ("two.test", "http-01", "port 80", "forward", "dns", "firewall", "retry"):
        assert word in message
    assert deployment.requests == [
        ("one.test", "/.well-known/acme-challenge/challenge_0"),
        ("two.test", "/.well-known/acme-challenge/challenge_1"),
    ]
    assert deployment.actions == []


def test_forwarded_challenges_reach_hub(deployment):
    acme.renew_if_needed(deployment.cfg)
    assert deployment.requests == [
        ("one.test", "/.well-known/acme-challenge/challenge_0"),
        ("two.test", "/.well-known/acme-challenge/challenge_1"),
    ]
    assert deployment.actions == ["challenge_0", "challenge_1", "finalize", "install"]


def test_valid_authorizations_need_no_preflight(deployment):
    deployment.valid.update(deployment.domains)
    acme.renew_if_needed(deployment.cfg)
    assert deployment.requests == []
    assert deployment.actions == ["finalize", "install"]


@pytest.mark.parametrize("identifiers,valid", [
    ([("dns", "one.test")], set()),
    ([("dns", "one.test"), ("dns", "one.test")], set()),
    ([("dns", "one.test"), ("dns", "other.test")], {"other.test"}),
    ([("dns", "one.test"), ("ip", "two.test")], {"two.test"}),
], ids=["omitted", "duplicate", "wrong-valid-name", "wrong-valid-type"])
def test_incomplete_or_mismatched_authorizations_stop_order(deployment, identifiers, valid):
    deployment.identifiers = identifiers
    deployment.valid = valid
    with pytest.raises(acme.AcmeError):
        acme.renew_if_needed(deployment.cfg)
    assert deployment.actions == []


def test_valid_plus_pending_checks_only_pending(deployment):
    deployment.valid.add("one.test")
    acme.renew_if_needed(deployment.cfg)
    assert deployment.requests == [("two.test", "/.well-known/acme-challenge/challenge_1")]
    assert deployment.actions == ["challenge_1", "finalize", "install"]


def test_denied_egress_explains_outbound_http_and_proxy(deployment, monkeypatch):
    denied = Mock(side_effect=acme.egress.EgressError("policy denied"))
    monkeypatch.setattr(acme.egress, "create_connection", denied)
    with pytest.raises(acme.AcmeError) as exc:
        acme.renew_if_needed(deployment.cfg)
    denied.assert_called_once()
    assert denied.call_args.args[0] == (deployment.ip, 80)
    assert deployment.requests == deployment.actions == []
    for word in ("one.test", "outbound http", "port 80", "connect", "proxy", "retry"):
        assert word in str(exc.value).lower()


def test_private_resolution_refused_before_connect(deployment):
    deployment.ip = "127.0.0.1"
    with pytest.raises(acme.AcmeError):
        acme.renew_if_needed(deployment.cfg)
    assert deployment.requests == deployment.actions == []


@pytest.mark.parametrize("field,value", [
    ("identifiers", [("dns", "unrequested.test"), ("dns", "two.test")]),
    ("token", "challenge_bad/../path"),
    ("extra_ips", ["10.0.0.1"]),
])
def test_unsafe_challenge_refused_before_connect(deployment, field, value):
    setattr(deployment, field, value)
    with pytest.raises(acme.AcmeError):
        acme.renew_if_needed(deployment.cfg)
    assert deployment.requests == deployment.actions == []


def test_manual_renewal_refuses_before_helper_upload(deployment, monkeypatch):
    deployment.modes["one.test"] = "tls-only"
    monkeypatch.setattr(routes_certs.policy, "load_policy", lambda: deployment.policy)
    helper = AsyncMock(return_value={"cert": {}})
    ctx = SimpleNamespace(page=SimpleNamespace(_helper=helper, audit=Mock()), emit=Mock())
    with pytest.raises(setup_page.Refused, match="HTTP-01") as exc:
        asyncio.run(routes_certs.acme_renew(ctx, SimpleNamespace(state=SimpleNamespace()), {}))
    assert exc.value.status == 400
    assert deployment.requests == [("one.test", "/.well-known/acme-challenge/challenge_0")]
    helper.assert_not_called()
    ctx.emit.assert_not_called()
    ctx.page.audit.assert_not_called()
    assert deployment.actions == []


def test_helper_registration_alone_cannot_prove_hub_visibility(deployment, monkeypatch):
    monkeypatch.setattr(ops_certs, "_pg_load_policy", lambda: deployment.policy)
    restart = Mock()
    monkeypatch.setattr(ops_certs, "_restart_kit", restart)
    deployment.modes["one.test"] = "missing"
    with pytest.raises(ops_certs.Refused, match="HTTP-01") as exc:
        ops_certs._cert_acme_renew({})
    assert exc.value.status == 400
    assert deployment.requests == [("one.test", "/.well-known/acme-challenge/challenge_0")]
    restart.assert_not_called()
    assert deployment.actions == []


@pytest.mark.parametrize("days_left", [1, 31])
def test_scheduled_failure_and_threshold_skip(deployment, monkeypatch, days_left):
    deployment.modes["one.test"] = "missing"
    monkeypatch.setattr(acme.certs, "cert_info", lambda: {"days_left": days_left})
    csr_der, _ = acme._build_csr(deployment.domains)
    csr = x509.load_der_x509_csr(csr_der).public_bytes(Encoding.PEM).decode("ascii")
    helper = Mock(return_value={"ok": True, "csr": csr})
    monkeypatch.setattr(scheduler, "_ask_helper", helper)
    assert scheduler._check_acme_renewal(deployment.policy) is False
    if days_left == 1:
        helper.assert_called_once_with({"op": "acme_csr"})
        assert deployment.requests == [("one.test", "/.well-known/acme-challenge/challenge_0")]
    else:
        helper.assert_not_called()
        assert deployment.requests == []
    assert deployment.actions == []
