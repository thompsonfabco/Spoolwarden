"""Server wave 3, auth group: the SSO address a first save defaults to is the one the browser used over HTTPS, and never
a loopback address (review note on RTA-X0087)."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from spoolwarden import config, setup_code
from spoolwarden.enterprise import policy
from spoolwarden.setup_console.enterprise import routes_sso

HUB_OWN = "https://fkhost.local"   # the Hub's own address the stub base_url gives


class _Page:
    """A page stand-in: the helper requests the route sent are kept."""

    def __init__(self):
        self.helper_calls = []   # the requests that reached the helper

    async def _helper(self, req):
        self.helper_calls.append(req)
        return {}

    def audit(self, *_a, **_k):
        return None


def _save(monkeypatch, scheme, netloc):
    monkeypatch.setattr(routes_sso.policy, "load_policy", lambda: copy.deepcopy(policy.DEFAULTS))
    monkeypatch.setattr(setup_code, "base_url", lambda cfg: HUB_OWN + "/")
    monkeypatch.setattr(config, "load", lambda: {})
    ctx = SimpleNamespace(page=_Page(), emit=lambda *a, **k: None)
    request = SimpleNamespace(state=SimpleNamespace(enterprise_user=None), url=SimpleNamespace(scheme=scheme, netloc=netloc))
    asyncio.run(routes_sso.oidc_save(ctx, request, {"issuer_url": "https://idp.example", "client_id": "c"}))
    return ctx.page.helper_calls[-1]["oidc"]["redirect_uri"]


def test_a_save_through_a_tls_proxy_defaults_to_https(monkeypatch):
    assert _save(monkeypatch, "http", "hub.example") == "https://hub.example/auth/oidc/callback"


@pytest.mark.parametrize("netloc", ("127.0.0.1:8710", "localhost", "[::1]:8710"))
def test_a_save_from_a_loopback_address_defaults_to_the_hubs_own_address(monkeypatch, netloc):
    assert _save(monkeypatch, "https", netloc) == HUB_OWN + "/auth/oidc/callback"


def test_a_save_from_a_lan_name_keeps_that_name(monkeypatch):
    assert _save(monkeypatch, "https", "hub.example:8710") == "https://hub.example:8710/auth/oidc/callback"
