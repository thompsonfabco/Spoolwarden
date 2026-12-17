"""Tests for enterprise ACME v2 HTTP-01 challenge, certificate issuance, and renewal."""
from __future__ import annotations

import base64
import datetime as dt
import json

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, setup_page
from spoolwarden.enterprise import acme_client, certs


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("workshop-hub", ["127.0.0.1"], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    yield tmp_path


class _FakeHelper:
    async def __call__(self, req):
        return {"ok": True}


def _b64u_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _make_ca():
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ACME Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    return ca_key, ca_cert


# ---------------------------------------------------------------------------
# 1. Challenge registration & /.well-known/acme-challenge/{token} route
# ---------------------------------------------------------------------------


def test_challenge_store_and_http_route():
    token = "tok-acme-http01-abc"
    key_auth = "tok-acme-http01-abc.thumbprint-xyz"
    acme_client.clear_challenge(token)
    assert acme_client.get_challenge(token) is None

    page = setup_page.SetupPage(helper=_FakeHelper(), hosts=lambda: {"workshop-hub"})
    client = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )

    assert client.get(f"/.well-known/acme-challenge/{token}").status_code == 404

    acme_client.register_challenge(token, key_auth)
    assert acme_client.get_challenge(token) == key_auth
    resp = client.get(f"/.well-known/acme-challenge/{token}")
    assert resp.status_code == 200
    assert resp.text == key_auth
    assert resp.headers["content-type"].startswith("text/plain")

    acme_client.clear_challenge(token)
    assert acme_client.get_challenge(token) is None
    assert client.get(f"/.well-known/acme-challenge/{token}").status_code == 404


# ---------------------------------------------------------------------------
# 2. obtain_certificate() with mocked ACME v2 endpoints installing real EC cert
# ---------------------------------------------------------------------------


def test_obtain_certificate_installs_real_ec_cert_via_cert_upload(monkeypatch, pg_store):
    from test_w00_acme_preflight import forward_http

    forward_http(monkeypatch)
    monkeypatch.setattr(acme_client, "_POLL_INTERVAL", 0.0)
    ca_key, ca_cert = _make_ca()
    issued_chain_pem: bytes | None = None
    observed_challenge_during_trigger: str | None = None
    nonce_counter = {"n": 0}
    order_state = {
        "status": "pending",
        "finalize": "https://acme.test/finalize/1",
        "certificate": None,
    }

    def next_nonce() -> str:
        nonce_counter["n"] += 1
        return f"nonce-{nonce_counter['n']}"

    def decode_jws(body: bytes | None) -> dict:
        outer = json.loads((body or b"{}").decode("utf-8"))
        if not outer.get("payload"):
            return {}
        return json.loads(_b64u_decode(outer["payload"]).decode("utf-8"))

    def mock_http(method: str, url: str, *, headers=None, body=None):
        nonlocal issued_chain_pem, observed_challenge_during_trigger
        if url == "https://acme.test/directory" and method == "GET":
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps(
                    {
                        "newNonce": "https://acme.test/new-nonce",
                        "newAccount": "https://acme.test/new-account",
                        "newOrder": "https://acme.test/new-order",
                    }
                ),
            )
        if url == "https://acme.test/new-nonce":
            return 200, {"Replay-Nonce": next_nonce()}, b""
        if url == "https://acme.test/new-account":
            return (
                201,
                {"Location": "https://acme.test/acct/1", "Replay-Nonce": next_nonce()},
                json.dumps({"status": "valid"}),
            )
        if url == "https://acme.test/new-order":
            return (
                201,
                {"Location": "https://acme.test/order/1", "Replay-Nonce": next_nonce()},
                json.dumps(
                    {
                        "status": "pending",
                        "authorizations": ["https://acme.test/authz/1", "https://acme.test/authz/2"],
                        "finalize": "https://acme.test/finalize/1",
                    }
                ),
            )
        if url == "https://acme.test/authz/1":
            return (
                200,
                {"Replay-Nonce": next_nonce()},
                json.dumps(
                    {
                        "status": "pending",
                        "identifier": {"type": "dns", "value": "hub.corp.local"},
                        "challenges": [
                            {
                                "type": "http-01",
                                "token": "chal-tok-1",
                                "url": "https://acme.test/chal/1",
                            }
                        ],
                    }
                ),
            )
        if url == "https://acme.test/authz/2":
            return (
                200,
                {"Replay-Nonce": next_nonce()},
                json.dumps({"status": "valid", "identifier": {"type": "ip", "value": "10.0.0.10"}}),
            )
        if url == "https://acme.test/chal/1":
            observed_challenge_during_trigger = acme_client.get_challenge("chal-tok-1")
            order_state["status"] = "ready"
            return 200, {"Replay-Nonce": next_nonce()}, json.dumps({"status": "valid"})
        if url == "https://acme.test/order/1":
            return 200, {"Replay-Nonce": next_nonce()}, json.dumps(order_state)
        if url == "https://acme.test/finalize/1":
            payload = decode_jws(body)
            csr = x509.load_der_x509_csr(_b64u_decode(payload["csr"]))
            san_ext = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            now = dt.datetime.now(dt.timezone.utc)
            leaf = (
                x509.CertificateBuilder()
                .subject_name(csr.subject)
                .issuer_name(ca_cert.subject)
                .public_key(csr.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(minutes=5))
                .not_valid_after(now + dt.timedelta(days=90))
                .add_extension(san_ext, critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(ca_key, hashes.SHA256())
            )
            issued_chain_pem = (
                leaf.public_bytes(serialization.Encoding.PEM)
                + ca_cert.public_bytes(serialization.Encoding.PEM)
            )
            order_state["status"] = "valid"
            order_state["certificate"] = "https://acme.test/cert/1"
            return 200, {"Replay-Nonce": next_nonce()}, json.dumps(order_state)
        if url == "https://acme.test/cert/1":
            assert issued_chain_pem is not None
            return 200, {"Replay-Nonce": next_nonce()}, issued_chain_pem
        raise AssertionError(f"Unexpected ACME request: {method} {url}")

    info = acme_client.obtain_certificate(
        "https://acme.test/directory",
        ["hub.corp.local", "10.0.0.10"],
        email="ops@corp.local",
        http_client=mock_http,
    )

    assert observed_challenge_during_trigger is not None
    assert observed_challenge_during_trigger.startswith("chal-tok-1.")
    assert acme_client.get_challenge("chal-tok-1") is None
    assert "hub.corp.local" in info["subject"]
    assert "hub.corp.local" in info["sans"]
    assert "10.0.0.10" in info["sans"]
    assert info["chain_length"] == 2
    assert info["self_signed"] is False
    assert certs.cert_info()["sha256_fingerprint"] == info["sha256_fingerprint"]


# ---------------------------------------------------------------------------
# 3. renew_if_needed() threshold logic
# ---------------------------------------------------------------------------


def test_renew_if_needed_skips_and_renews(monkeypatch):
    calls: list[tuple] = []

    monkeypatch.setattr(
        acme_client,
        "obtain_certificate",
        lambda directory_url, domains, email="", ca_pem="": (
            calls.append((directory_url, domains, email, ca_pem)) or {"days_left": 90}
        ),
    )

    cfg = {
        "directory_url": "https://acme.test/directory",
        "domains": ["hub.corp.local"],
        "email": "ops@corp.local",
        "renew_days_before": 30,
    }

    # Not expiring soon -> skip
    monkeypatch.setattr(certs, "cert_info", lambda: {"days_left": 60})
    assert acme_client.renew_if_needed(cfg) is None
    assert calls == []

    # Expiring within threshold -> renew
    monkeypatch.setattr(certs, "cert_info", lambda: {"days_left": 10})
    res = acme_client.renew_if_needed(cfg, ca_pem="CA-PEM")
    assert res == {"days_left": 90}
    assert calls == [("https://acme.test/directory", ["hub.corp.local"], "ops@corp.local", "CA-PEM")]
