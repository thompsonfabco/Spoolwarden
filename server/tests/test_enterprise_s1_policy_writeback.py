"""Server wave 1, auth group: a policy save does not write the redacted placeholder back as a value (RTA-X0355)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from spoolwarden import redact
from spoolwarden.enterprise import policy
from spoolwarden.setup_console.enterprise import routes_policy, routes_audit_siem
from spoolwarden.setup_page import Refused

HIDDEN = redact.HIDDEN   # what GET /setup/api/enterprise/overview shows in place of an address


class _Page:
    """A page stand-in: the request that reaches the helper is kept."""

    def __init__(self):
        self.helper_calls = []   # the helper requests the route sent

    async def _helper(self, req):
        self.helper_calls.append(req)
        return {"policy": {"toggles": {}}}

    def audit(self, *_a, **_k):
        return None


def _save(monkeypatch, body):
    monkeypatch.setattr(policy, "load_policy", lambda **kw: {"toggles": {}})

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(routes_policy, "_before_audit_change", _noop)
    ctx = SimpleNamespace(page=_Page(), emit=lambda *a, **k: None)
    request = SimpleNamespace(state=SimpleNamespace(enterprise_user=None))
    asyncio.run(routes_policy.set_toggles(ctx, request, body))
    return ctx.page.helper_calls[0]


@pytest.mark.parametrize("section,key", [
    ("siem", "webhook_url"), ("ldap", "url"), ("saml", "idp_sso_url"), ("saml", "sp_base_url"),
    ("saml", "idp_slo_url"), ("oidc", "issuer_url"), ("oidc", "redirect_uri"), ("acme", "directory_url"),
])
def test_x0355_a_redacted_address_in_the_policy_snapshot_is_not_saved(monkeypatch, section, key):
    """The page posts back the whole snapshot it read, with a hidden address as `<hidden>`: that is `unchanged`."""
    snapshot = {"sessions": {"client_abs_s": 600}, section: {key: HIDDEN, "starttls": True}}
    req = _save(monkeypatch, {"toggles": {"rbac": True}, "policy": snapshot})
    assert key not in req["policy"].get(section, {})
    assert req["policy"]["sessions"] == {"client_abs_s": 600}
    assert req["policy"].get(section, {}).get("starttls") is True


def test_x0355_a_partly_redacted_address_is_not_saved_either(monkeypatch):
    req = _save(monkeypatch, {"policy": {"siem": {"webhook_url": f"{HIDDEN}:8443/path", "syslog_port": 6514}}})
    assert req["policy"]["siem"] == {"syslog_port": 6514}


def test_x0355_a_real_address_and_an_explicit_clear_still_save(monkeypatch):
    req = _save(monkeypatch, {"policy": {"siem": {"webhook_url": "https://siem.example/hook"}}})
    assert req["policy"]["siem"]["webhook_url"] == "https://siem.example/hook"
    req = _save(monkeypatch, {"policy": {"siem": {"webhook_url": ""}}})
    assert req["policy"]["siem"]["webhook_url"] == ""


def test_x0355_a_section_sent_on_its_own_is_filtered_too(monkeypatch):
    req = _save(monkeypatch, {"siem": {"webhook_url": HIDDEN, "syslog_host": "log.example"}})
    assert req["siem"] == {"syslog_host": "log.example"}
