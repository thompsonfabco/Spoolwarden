"""Reauthentication at the identity provider, wired from the Hub's sign-in routes (RC-4), and the sign-in time a
federated answer without one records.

- `/auth/oidc/login?reauth=<n>` and `/auth/saml/login?reauth=<n>` start a provider sign-in that forces a new sign-in
  there (`reauth` 1) and asks for a multi-factor one (`reauth` 2); the value is clamped to 0..2, anything else is an
  ordinary sign-in.
- A provider sign-in again that still falls short (403 `step_up_unavailable`) sends the browser back to the page it
  left, with `sso_error=step_up_unavailable` for the page to say so.
- The SAML and OIDC providers, and a federated PKCE code, record a day-old sign-in time when none is given.
- A SAML session's amr is ("fed",) (RC-3).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import secrets
import urllib.parse
import zlib
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import oidc_auth, policy, saml_auth, sessions
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.pending import PendingSignIn
from spoolwarden.enterprise.auth.providers import OidcProvider, SamlProvider
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store.repos import sessions as sessions_repo
from spoolwarden.setup_console import enterprise as enterprise_tab

BASE = "https://workshop-hub:8710"
MFA_CONTEXTS = [
    "https://refeds.org/profile/mfa",
    "http://schemas.microsoft.com/claims/multipleauthn",
]
DAY_S = 24 * 3600


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    helper_client.set_transport(setup_helper.handle)
    enterprise_tab._SSO_UI_META.clear()
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "saml_sso": True,
                           "oidc_sso": True, "sso_jit_provisioning": True, "admins_local_only": False})
    pol["saml"].update({"sp_base_url": BASE, "idp_entity_id": "https://idp.example.com/entity",
                        "idp_sso_url": "https://idp.example.com/sso", "jit_provision": True,
                        "default_role": "operator"})
    pol["oidc"].update({"enabled": True, "client_id": "fk-client", "issuer_url": "https://idp.example.com",
                        "redirect_uri": f"{BASE}/auth/oidc/callback", "jit_provision": True,
                        "default_role": "operator"})
    pol["sso"]["mfa_contexts"] = list(MFA_CONTEXTS)
    policy.save_policy(pol)
    real = oidc_auth.build_auth_url

    def fixed_endpoint(cfg, redirect_uri, **kw):           # no discovery over the network
        return real({**cfg, "authorization_endpoint": "https://idp.example.com/auth"}, redirect_uri, **kw)
    monkeypatch.setattr(oidc_auth, "build_auth_url", fixed_endpoint)
    yield
    helper_client.set_transport(None)
    enterprise_tab._SSO_UI_META.clear()


def _client(peer: str = "192.168.1.20") -> TestClient:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(peer, 1234), base_url=BASE)


def _oidc_query(c: TestClient, **params) -> dict:
    r = c.get("/auth/oidc/login", params=params, follow_redirects=False)
    assert r.status_code == 302, r.text
    return parse_qs(urlsplit(r.headers["location"]).query)


def _authn_request_xml(c: TestClient, **params) -> str:
    r = c.get("/auth/saml/login", params=params, follow_redirects=False)
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    raw = base64.b64decode(urllib.parse.unquote(q["SAMLRequest"][0]))
    return zlib.decompress(raw, -zlib.MAX_WBITS).decode("utf-8")


# ---------------------------------------------------------------- RC-4: the routes pass `reauth`


@pytest.mark.parametrize("value", ["2", "9"])
def test_rc4_oidc_login_reauth_2_forces_a_multi_factor_sign_in(value):
    q = _oidc_query(_client(), reauth=value)
    assert q["prompt"] == ["login"] and q["max_age"] == ["0"], q
    assert q["acr_values"] == [" ".join(MFA_CONTEXTS)], q


def test_rc4_oidc_login_reauth_1_forces_a_fresh_sign_in_only():
    q = _oidc_query(_client(), reauth="1")
    assert q["prompt"] == ["login"] and q["max_age"] == ["0"] and "acr_values" not in q, q


@pytest.mark.parametrize("params", [{}, {"reauth": "x"}, {"reauth": "-1"}, {"reauth": ""}, {"reauth": "0"}])
def test_rc4_oidc_login_without_a_valid_reauth_is_a_plain_sign_in(params):
    q = _oidc_query(_client(), **params)
    assert "prompt" not in q and "max_age" not in q and "acr_values" not in q, q


@pytest.mark.parametrize("value", ["2", "9"])
def test_rc4_saml_login_reauth_2_sends_force_authn_and_the_mfa_contexts(value):
    xml = _authn_request_xml(_client(), reauth=value)
    assert 'ForceAuthn="true"' in xml, xml
    assert '<samlp:RequestedAuthnContext Comparison="minimum">' in xml, xml
    for ref in MFA_CONTEXTS:
        assert f"<saml:AuthnContextClassRef>{ref}</saml:AuthnContextClassRef>" in xml, xml


def test_rc4_saml_login_reauth_1_sends_force_authn_only():
    xml = _authn_request_xml(_client(), reauth="1")
    assert 'ForceAuthn="true"' in xml and "RequestedAuthnContext" not in xml, xml


@pytest.mark.parametrize("params", [{}, {"reauth": "x"}, {"reauth": "-1"}])
def test_rc4_saml_login_without_a_valid_reauth_is_a_plain_sign_in(params):
    xml = _authn_request_xml(_client(), **params)
    assert "ForceAuthn" not in xml and "RequestedAuthnContext" not in xml, xml


@pytest.mark.parametrize("value,want", [
    (None, 0), ("", 0), ("x", 0), ("1.5", 0), ("-3", 0), ("0", 0), ("1", 1), ("2", 2), (" 2 ", 2), ("9", 2),
    ("99999999999999999999", 2),
])
def test_rc4_reauth_value_is_clamped(value, want):
    assert enterprise_tab._reauth_aal(value) == want


# ---------------------------------------------------------------- RC-4: a short answer goes back to the page


def _oidc_short_answer(monkeypatch, username: str):
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: {
        "issuer": "https://idp.example.com", "subject": f"sub-{username}", "username": username, "groups": [],
        "email": "", "display_name": "", "idp_amr": ["pwd"], "idp_acr": "",
        "auth_time": dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5)})


def test_rc4_oidc_reauth_still_short_returns_to_the_page_with_sso_error(monkeypatch):
    c = _client()
    q = _oidc_query(c, reauth="2", next="/setup?tab=x#enterprise/users")
    _oidc_short_answer(monkeypatch, "wire-oidc-short")
    r = c.get("/auth/oidc/callback", params={"code": "idp-code", "state": q["state"][0]}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/setup?tab=x&sso_error=step_up_unavailable#enterprise/users"
    # the short session is ended, never handed to the browser
    assert not any(ln.startswith(f"{enterprise_tab.SESSION_COOKIE}=") for ln in r.headers.get_list("set-cookie"))


def test_rc4_oidc_ordinary_sign_in_with_the_same_answer_is_not_refused(monkeypatch):
    c = _client()
    q = _oidc_query(c, next="/setup")
    _oidc_short_answer(monkeypatch, "wire-oidc-plain")
    r = c.get("/auth/oidc/callback", params={"code": "idp-code", "state": q["state"][0]}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/setup"
    assert any(ln.startswith(f"{enterprise_tab.SESSION_COOKIE}=") for ln in r.headers.get_list("set-cookie"))


def test_rc4_saml_reauth_still_short_returns_to_the_page_with_sso_error(monkeypatch):
    c = _client()
    r = c.get("/auth/saml/login", params={"reauth": "2", "next": "/setup#enterprise/sso"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    nonce = c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    req_id = str(enterprise_tab._SSO_UI_META.get(nonce, {}).get("request_id") or "")
    assert req_id
    monkeypatch.setattr(saml_auth, "process_acs_response", lambda resp, cfg: {
        "in_response_to": req_id, "issuer": "https://idp.example.com/entity", "subject": "wire-saml-short",
        "username": "wire-saml-short", "groups": [], "email": "", "display_name": "", "session_index": "",
        "idp_amr": (), "idp_acr": "", "auth_time": dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5)})
    relay = saml_auth.relay_state_for(c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE))
    r = c.post("/auth/saml/acs", data={"SAMLResponse": base64.b64encode(b"<x/>").decode(), "RelayState": relay},
               follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/setup?sso_error=step_up_unavailable#enterprise/sso"


@pytest.mark.parametrize("path,want", [
    ("/setup", "/setup?sso_error=step_up_unavailable"),
    ("/setup#printers", "/setup?sso_error=step_up_unavailable#printers"),
    ("/intake?x=1", "/intake?x=1&sso_error=step_up_unavailable"),
])
def test_rc4_sso_error_marker_goes_before_the_fragment(path, want):
    assert enterprise_tab._with_sso_error(path, "step_up_unavailable") == want


# ---------------------------------------------------------------- RC-4: no sign-in time is a day old


def _ctx() -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="198.51.100.5", user_agent="pytest")


def _pending() -> PendingSignIn:
    ref = f"pend_{secrets.token_hex(8)}"
    now = dt.datetime.now(dt.timezone.utc)
    return PendingSignIn(
        ref=ref, ref_hash=hashlib.sha256(ref.encode("utf-8")).digest(), user_id=None, client_kind="browser",
        client_type="hub", client_ip="198.51.100.5", network="", pkce_challenge="",
        redirect_uri=f"{BASE}/auth/oidc/callback", first_method=None, amr=(), phishing_resistant=False,
        satisfied=(), fails=0, created_at=now, expires_at=now + dt.timedelta(seconds=300),
    )


def _day_old(at: dt.datetime) -> bool:
    age = (dt.datetime.now(dt.timezone.utc) - at).total_seconds()
    return DAY_S - 60 <= age <= DAY_S + 60


def test_rc4_oidc_provider_records_a_day_old_sign_in_without_auth_time(monkeypatch):
    monkeypatch.setattr(oidc_auth, "get_oidc_secrets", lambda: ("", ""))
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: {
        "issuer": "https://idp.example.com", "subject": "sub-wire-noat", "username": "wire-noat", "groups": [],
        "email": "", "display_name": ""})
    res = OidcProvider().verify(_pending(), None, {"code": "c", "state": "s"}, policy.load_policy(), _ctx())
    assert _day_old(res.auth_time), res.auth_time


def test_rc4_saml_provider_records_a_day_old_sign_in_without_authn_instant(monkeypatch):
    pend = _pending()
    req_id = saml_auth.request_id_for(pend.ref)
    monkeypatch.setattr(saml_auth, "process_acs_response", lambda resp, cfg: {
        "in_response_to": req_id, "issuer": "https://idp.example.com/entity", "subject": "wire-saml-noat",
        "username": "wire-saml-noat", "groups": [], "email": "", "display_name": "", "session_index": ""})
    res = SamlProvider().verify(pend, None, {"SAMLResponse": "eA=="}, policy.load_policy(), _ctx())
    assert _day_old(res.auth_time), res.auth_time


def test_rc4_federated_pkce_code_without_auth_time_records_a_day_old_sign_in(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(sessions_repo, "pkce_put_federated", lambda tx, **kw: seen.update(kw))
    sessions.create_federated_pkce_code(
        {"id": "usr_0123456789abcdef", "source": "oidc"}, "client", "challenge", "http://127.0.0.1:4444/cb",
        auth_method="oidc", tx=SimpleNamespace(),
    )
    assert _day_old(seen["auth_time"]), seen


def test_rc4_federated_pkce_code_keeps_a_given_auth_time(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(sessions_repo, "pkce_put_federated", lambda tx, **kw: seen.update(kw))
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)
    sessions.create_federated_pkce_code(
        {"id": "usr_0123456789abcdef", "source": "oidc"}, "client", "challenge", "http://127.0.0.1:4444/cb",
        auth_method="oidc", auth_time=at, tx=SimpleNamespace(),
    )
    assert seen["auth_time"] == at, seen


# ---------------------------------------------------------------- RC-4: both browser clients (source; no browser test covers them)


@pytest.mark.parametrize("rel", ["setup_static/setup_enterprise_auth.js", "web/static/app-core.js"])
def test_rc4_clients_ask_for_the_required_aal_and_say_a_short_answer(rel):
    from pathlib import Path

    text = (Path(setup_page.__file__).resolve().parents[1] / rel).read_text(encoding="utf-8")
    assert "/login?next=${encodeURIComponent(next)}&reauth=${aal}`" in text
    assert "required_aal) || 1" in text
    assert '"sso_error") !== "step_up_unavailable"' in text
    assert 'SW.t("ent_auth_step_up_sso_unavailable")' in text
