"""RG-003 (A-99), Hub half: the SAML start sends an opaque RelayState and keeps the pending reference only in the
browser's `__Host-` cookie; the ACS takes a posted RelayState only when it is the one worked out from that cookie; the
JSON `factor/verify` route refuses redirect sign-ins (SAML, OIDC), which complete only on their own return route; and
the page the sign-in started from is where it returns (RelayState no longer carries the reference, so it is kept).

Each refusal is recorded as `auth.login_failed`. Run against the setup page's real routes and the PostgreSQL store."""
from __future__ import annotations

import base64
import secrets
from urllib.parse import parse_qs, urlparse

import pytest

from spoolwarden.enterprise import oidc_auth, saml_auth, sessions
from spoolwarden.setup_console import enterprise as enterprise_tab
from test_enterprise_fix_g4_sso_net import (  # noqa: F401  (enterprise_env is an autouse fixture)
    ORIGIN,
    _client,
    _saml_policy,
    _saml_request_id,
    enterprise_env,
)

_RESP = base64.b64encode(b"<x/>").decode()


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(enterprise_tab.context, "_emit", lambda kind, subject, data=None, **kw: seen.append((kind, data or {})))
    return seen


def _start(c, next_path: str = ""):
    params = {"next": next_path} if next_path else {}
    r = c.get("/auth/saml/login", params=params, follow_redirects=False)
    assert r.status_code == 302, r.text
    relay = parse_qs(urlparse(r.headers["location"]).query)["RelayState"][0]
    ref = c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    assert ref
    return ref, relay


def _idp_answers(monkeypatch, req_id: str, name: str) -> None:
    monkeypatch.setattr(saml_auth, "process_acs_response", lambda resp, cfg: {
        "in_response_to": req_id, "issuer": "https://idp.example.com/entity", "subject": name, "username": name,
        "groups": [], "email": "", "display_name": "", "session_index": ""})


def _signed_in(c) -> bool:
    tok = c.cookies.get(sessions.SESSION_COOKIE)
    return bool(tok) and sessions.validate_session(tok, touch=False) is not None


def test_rg003_the_start_sends_no_pending_reference_as_relay_state():
    _saml_policy()
    ref, relay = _start(_client())
    assert relay != ref and ref not in relay
    assert relay == saml_auth.relay_state_for(ref)


def test_rg003_captured_relay_state_and_response_complete_nothing_on_factor_verify(monkeypatch, emitted):
    """The captured POST's RelayState, or the reference itself, sent with the response to the JSON route from another
    browser: before, the RelayState was the reference and this completed with a session token."""
    _saml_policy()
    victim = _client()
    ref, relay = _start(victim)
    _idp_answers(monkeypatch, _saml_request_id(ref), "rg003-victim")
    attacker = _client("192.168.1.66")
    for pending_ref in (relay, ref):
        r = attacker.post("/auth/factor/verify", headers=ORIGIN,
                          json={"pending_ref": pending_ref, "provider": "saml", "proof": {"saml_response": _RESP}})
        assert r.status_code == 400, r.text
        assert r.json().get("code") == "factor_not_applicable", r.text
        assert not _signed_in(attacker)
    assert [d.get("reason") for k, d in emitted if k == "auth.login_failed"] == ["factor_not_applicable"] * 2

    # the victim's own browser still completes with the RelayState the IdP was sent
    r = victim.post("/auth/saml/acs", data={"SAMLResponse": _RESP, "RelayState": relay}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert _signed_in(victim)


def test_rg003_factor_verify_refuses_an_oidc_answer_too(monkeypatch, emitted):
    def _never(*a, **kw):
        raise AssertionError("an OIDC code was redeemed through factor/verify")
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", _never)
    c = _client("192.168.1.66")
    r = c.post("/auth/factor/verify", headers=ORIGIN,
               json={"pending_ref": secrets.token_urlsafe(24), "provider": "oidc",
                     "proof": {"code": "leaked", "state": "leaked"}})
    assert r.status_code == 400, r.text
    assert r.json().get("code") == "factor_not_applicable", r.text
    assert [d.get("reason") for k, d in emitted if k == "auth.login_failed"] == ["factor_not_applicable"]


@pytest.mark.parametrize("posted", ["", "/setup", "other-browser"])
def test_rg003_acs_refuses_a_relay_state_not_of_this_browser(monkeypatch, emitted, posted):
    _saml_policy()
    c = _client()
    ref, relay = _start(c)
    _idp_answers(monkeypatch, _saml_request_id(ref), "rg003-acs")
    if posted == "other-browser":
        posted = _start(_client("192.168.1.66"))[1]
    r = c.post("/auth/saml/acs", data={"SAMLResponse": _RESP, "RelayState": posted}, follow_redirects=False)
    assert r.status_code == 401, r.text
    assert not _signed_in(c)
    assert [d.get("reason") for k, d in emitted if k == "auth.login_failed"] == ["nonce_mismatch"]

    # the refusal spent nothing: the same browser's own RelayState still completes
    r = c.post("/auth/saml/acs", data={"SAMLResponse": _RESP, "RelayState": relay}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert _signed_in(c)


def test_rg003_the_sign_in_returns_to_the_page_it_started_from(monkeypatch):
    """The IdP echoes the RelayState it was sent: when that was the reference, the return path was lost (/setup)."""
    _saml_policy()
    c = _client()
    ref, relay = _start(c, "/setup#enterprise/sso")
    _idp_answers(monkeypatch, _saml_request_id(ref), "rg003-return")
    r = c.post("/auth/saml/acs", data={"SAMLResponse": _RESP, "RelayState": relay}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/setup#enterprise/sso"
    assert _signed_in(c)
