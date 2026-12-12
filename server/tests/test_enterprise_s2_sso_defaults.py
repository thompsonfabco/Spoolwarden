"""Server wave 2, auth group: a first SSO save from the Hub page leaves a working configuration (RTA-X0087)."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import policy
from spoolwarden.setup_console.enterprise import routes_sso

HUB = "https://hub.example"   # the address the administrator reached the Hub page at


class _Page:
    """A page stand-in: the helper requests the route sent are kept."""

    def __init__(self):
        self.helper_calls = []   # the requests that reached the helper

    async def _helper(self, req):
        self.helper_calls.append(req)
        return {}

    def audit(self, *_a, **_k):
        return None


def _call(handler, body, stored, monkeypatch):
    pol = copy.deepcopy(policy.DEFAULTS)
    for section, values in stored.items():
        pol[section].update(values)
    monkeypatch.setattr(routes_sso.policy, "load_policy", lambda: pol)
    ctx = SimpleNamespace(page=_Page(), emit=lambda *a, **k: None)
    url = SimpleNamespace(scheme="https", netloc="hub.example")
    request = SimpleNamespace(state=SimpleNamespace(enterprise_user=None), url=url)
    asyncio.run(handler(ctx, request, body))
    return ctx.page.helper_calls[-1]


def test_oidc_first_save_defaults_the_redirect_to_the_hubs_callback(monkeypatch):
    sent = _call(routes_sso.oidc_save, {"issuer_url": "https://idp.example", "client_id": "c"}, {}, monkeypatch)
    assert sent["oidc"]["redirect_uri"] == f"{HUB}/auth/oidc/callback"


def test_oidc_save_keeps_a_stored_redirect(monkeypatch):
    stored = {"oidc": {"redirect_uri": "https://other.example/auth/oidc/callback"}}
    sent = _call(routes_sso.oidc_save, {"issuer_url": "https://idp.example"}, stored, monkeypatch)
    assert "redirect_uri" not in sent["oidc"]


def test_oidc_save_takes_the_redirect_the_form_sends(monkeypatch):
    sent = _call(routes_sso.oidc_save, {"redirect_uri": "https://mine.example/cb"}, {}, monkeypatch)
    assert sent["oidc"]["redirect_uri"] == "https://mine.example/cb"


def test_saml_first_save_defaults_the_sp_base_url_to_the_hub(monkeypatch):
    sent = _call(routes_sso.saml_save, {"idp_entity_id": "e", "idp_sso_url": "https://idp.example/sso"}, {}, monkeypatch)
    assert sent["saml"]["sp_base_url"] == HUB


def test_saml_save_keeps_a_stored_or_sent_sp_base_url(monkeypatch):
    stored = {"saml": {"sp_base_url": "https://other.example"}}
    sent = _call(routes_sso.saml_save, {"idp_entity_id": "e"}, stored, monkeypatch)
    assert "sp_base_url" not in sent["saml"]
    sent = _call(routes_sso.saml_save, {"sp_base_url": "https://mine.example"}, {}, monkeypatch)
    assert sent["saml"]["sp_base_url"] == "https://mine.example"
