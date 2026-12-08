"""Tests for enterprise network trusted_proxies XFF parsing and admin_allowlist enforcement."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.testclient import TestClient

from spoolwarden import config, pairing, setup_page
from spoolwarden.enterprise import policy


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("workshop-hub", ["127.0.0.1"], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})


class _FakeHelper:
    def __call__(self, req):
        return {"ok": True}


def _fake_request(peer_ip: str, xff: str = ""):
    headers = {}
    if xff:
        headers["x-forwarded-for"] = xff
    return SimpleNamespace(
        client=SimpleNamespace(host=peer_ip),
        headers=Headers(headers),   # a real request's headers: every X-Forwarded-For line is read (F-018)
    )


# ---------------------------------------------------------------------------
# 1. _client_key() with network.trusted_proxies
# ---------------------------------------------------------------------------


def test_client_key_trusted_proxies_and_anti_spoofing():
    pol = policy.load_policy()
    pol["network"]["trusted_proxies"] = ["10.0.0.0/8"]
    policy.save_policy(pol)

    # Trusted proxy peer -> extracts rightmost untrusted IP from X-Forwarded-For
    req_trusted = _fake_request("10.1.2.3", "198.51.100.1, 203.0.113.5, 10.0.0.2")
    assert setup_page.SetupPage._client_key(req_trusted) == "203.0.113.5"

    # Trusted proxy forwarding loopback -> normalized to "loopback"
    req_loopback = _fake_request("10.1.2.3", "127.0.0.1")
    assert setup_page.SetupPage._client_key(req_loopback) == "loopback"

    # Untrusted peer -> ignores X-Forwarded-For (anti-spoofing)
    req_untrusted = _fake_request("192.168.1.50", "203.0.113.5")
    assert setup_page.SetupPage._client_key(req_untrusted) == "192.168.1.50"


# ---------------------------------------------------------------------------
# 2. network.admin_allowlist on /setup/api/enterprise/*
# ---------------------------------------------------------------------------


def test_admin_allowlist_blocks_and_allows_enterprise_routes():
    pol = policy.load_policy()
    pol["network"]["trusted_proxies"] = ["10.0.0.0/8"]
    pol["network"]["admin_allowlist"] = ["192.168.10.0/24"]
    policy.save_policy(pol)

    page = setup_page.SetupPage(helper=_FakeHelper(), hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())

    # Direct non-allowlisted LAN IP -> 403 admin_ip_denied
    denied_client = TestClient(app, client=("192.168.1.50", 1234), base_url="https://workshop-hub:8710")
    r_denied = denied_client.get("/setup/api/enterprise/overview")
    assert r_denied.status_code == 403
    assert r_denied.json() == {"error": "admin_ip_denied"}

    # Direct allowlisted CIDR IP -> passes admin_allowlist gate (200)
    allowed_client = TestClient(app, client=("192.168.10.20", 1234), base_url="https://workshop-hub:8710")
    r_allowed = allowed_client.get("/setup/api/enterprise/overview")
    assert r_allowed.status_code == 200

    # Behind trusted proxy: allowlisted XFF passes, non-allowlisted XFF denied
    proxy_client = TestClient(app, client=("10.0.0.5", 1234), base_url="https://workshop-hub:8710")
    assert proxy_client.get("/setup/api/enterprise/overview", headers={"X-Forwarded-For": "192.168.10.99"}).status_code == 200
    r_proxy_denied = proxy_client.get("/setup/api/enterprise/overview", headers={"X-Forwarded-For": "192.168.99.99"})
    assert r_proxy_denied.status_code == 403
    assert r_proxy_denied.json() == {"error": "admin_ip_denied"}
