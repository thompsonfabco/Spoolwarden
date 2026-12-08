"""Enterprise fixes, group g4: forwarded client address (F-018, F-019), the loopback client login's consent page (F-031),
`__Host-` cookie names (F-044), pending SSO sign-ins under a flood (F-051), OIDC error replies (F-057), SAML group rules
and the Android SAML callback (F-058)."""
from __future__ import annotations

import base64
import hashlib
import html
import logging
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.testclient import TestClient

from spoolwarden import newnames
from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import oidc_auth, pending_cap, policy, saml_auth, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.setup_console import enterprise as enterprise_tab
from spoolwarden.setup_page import SetupPage

BASE = "https://workshop-hub:8710"
ORIGIN = {"Origin": BASE}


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
    getattr(enterprise_tab, "_CONSENT", {}).clear()
    yield
    helper_client.set_transport(None)
    getattr(enterprise_tab, "_CONSENT", {}).clear()
    enterprise_tab._SSO_UI_META.clear()


def _policy(**toggles) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **toggles})
    policy.save_policy(pol)
    return pol


def _client(peer: str = "127.0.0.1") -> TestClient:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(peer, 1234), base_url=BASE)


def _req(peer: str, xff_lines: list[str]) -> Request:
    headers = [(b"host", b"workshop-hub")] + [(b"x-forwarded-for", v.encode()) for v in xff_lines]
    return Request({"type": "http", "method": "GET", "path": "/setup/api/x", "headers": headers,
                    "client": (peer, 40000), "query_string": b""})


def _trust_proxy(cidr: str = "127.0.0.1/32") -> None:
    pol = policy.load_policy()
    pol["network"]["trusted_proxies"] = [cidr]
    policy.save_policy(pol)


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


# ---------- F-018: every X-Forwarded-For line, walked from the right ----------

def test_f018_two_forwarded_lines_give_the_proxy_appended_address():
    _trust_proxy()
    two = _req("127.0.0.1", ["10.1.1.10", "203.0.113.5"])    # client-sent line first, proxy-appended line last
    assert SetupPage._effective_client_ip(two) == "203.0.113.5"
    assert SetupPage._admin_ip_allowed(two, ["10.1.1.0/24"]) is False
    assert SetupPage._effective_client_ip(_req("127.0.0.1", ["203.0.113.5"])) == "203.0.113.5"
    # a trusted hop in the last line is skipped, the next one to its left is the client
    _trust_proxy("10.9.0.0/16")
    assert SetupPage._effective_client_ip(_req("10.9.0.1", ["198.51.100.7", "10.9.0.2"])) == "198.51.100.7"


def test_f018_no_other_raw_forwarded_for_read_in_the_server():
    root = Path(setup_page.__file__).resolve().parent.parent
    hits = []
    for path in root.rglob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"""headers\.(get|getlist)\(\s*["']x-forwarded-for""", line, re.I):
                hits.append(f"{path.relative_to(root).as_posix()}:{n}")
    walk = _line_of("setup_page/app.py", 'getlist("x-forwarded-for")')
    assert walk and hits == [f"setup_page/app.py:{walk}"], hits


def _line_of(name: str, needle: str) -> int:
    root = Path(setup_page.__file__).resolve().parent.parent
    for n, line in enumerate((root / name).read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return n
    return 0


# ---------- F-019: the home-network gate decides on the forwarded client ----------

def test_f019_home_network_gate_checks_the_client_behind_a_trusted_proxy():
    _trust_proxy()
    page = SetupPage.__new__(SetupPage)
    assert page._lan(_req("127.0.0.1", ["203.0.113.5"])) is False
    assert page._lan(_req("127.0.0.1", ["192.168.1.20"])) is True
    assert page._lan(_req("127.0.0.1", [])) is False               # a trusted proxy that names no client
    assert page._lan(_req("192.168.1.30", ["203.0.113.5"])) is True   # not a trusted proxy: its own address


def test_f019_unreadable_policy_closes_the_gate(monkeypatch):
    _trust_proxy()
    page = SetupPage.__new__(SetupPage)

    def boom():
        raise policy.PolicyError("corrupt")
    monkeypatch.setattr(policy, "load_policy", boom)
    assert page._lan(_req("127.0.0.1", ["203.0.113.5"])) is False
    assert page._lan(_req("127.0.0.1", [])) is False


def test_f019_module_off_keeps_the_raw_peer():
    _trust_proxy()
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    page = SetupPage.__new__(SetupPage)
    assert page._lan(_req("127.0.0.1", ["203.0.113.5"])) is True


def test_f019_auth_and_scim_routes_refuse_an_internet_client_behind_the_proxy():
    _policy()
    _trust_proxy()
    c = _client("127.0.0.1")
    xff = {"X-Forwarded-For": "203.0.113.5"}
    r = c.get("/auth/me", headers=xff)
    assert r.status_code == 403 and r.json()["error"] == setup_page.HOME_ONLY
    r = c.get("/scim/v2/Users", headers=xff)
    assert r.status_code == 403 and r.json()["detail"] == setup_page.HOME_ONLY
    r = c.get("/setup/api/state", headers=xff)
    assert r.status_code == 403
    assert c.get("/auth/me", headers={"X-Forwarded-For": "192.168.1.20"}).status_code == 200


# ---------- F-031: every client sign-in asks before it issues a code ----------

def _signed_in(c: TestClient, username: str = "pc_user") -> dict:
    u = users.create_user(username, "operator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    return u


def _form_fields(page_html: str) -> dict:
    return {html.unescape(m.group(1)): html.unescape(m.group(2))
            for m in re.finditer(r"<input type='hidden' name='([^']*)' value='([^']*)'>", page_html)}


def _to_consent(c: TestClient, r) -> tuple[dict, object]:
    """Follow a sign-in reply to the consent page: no code may have been sent anywhere on the way."""
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert "code=" not in loc and loc.startswith("/auth/client-login/consent?"), loc
    page = c.get(loc, follow_redirects=False)
    assert page.status_code == 200, page.text
    assert "code=" not in page.text
    return _form_fields(page.text), page


def _allow(c: TestClient, fields: dict, verifier: str, netloc: str = "127.0.0.1:9999") -> dict:
    r = c.post("/auth/client-login/consent", data=fields, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = urlparse(r.headers["location"])
    assert (loc.netloc, loc.path) == (netloc, "/cb")
    qs = parse_qs(loc.query)
    ex_out = signin.exchange_pkce(
        qs["code"][0], verifier, f"http://{netloc}/cb",
        ClientContext(kind="client", surface="pkce", client_type="pc-sync", client_ip="127.0.0.1"),
    )
    assert ex_out.state == "COMPLETE"
    tok = ex_out.session_token
    assert sessions.validate_session(tok) is not None
    return qs


def test_f031_client_login_shows_a_consent_page_and_issues_no_code_on_get():
    _policy()
    c = _client()
    _signed_in(c)
    verifier = "pc-sync-verifier-1234567890-abcdefghij-0123"
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256(verifier),
                                             "state": "xyz", "client_type": "pc-sync"}, follow_redirects=False)
    fields, page = _to_consent(c, r)
    assert set(fields) == {"id"}
    # the name comes from the server's list of known clients (F-080), with the redirect host and port
    assert "desktop sync" in page.text and "127.0.0.1" in page.text and "9999" in page.text and "pc_user" in page.text
    csp = page.headers["content-security-policy"]
    assert "form-action 'self' http://127.0.0.1:9999" in csp and "frame-ancestors 'none'" in csp
    assert page.headers["referrer-policy"] == "same-origin"


def test_f031_only_the_same_origin_post_from_this_browser_issues_the_code_once():
    _policy()
    c = _client()
    _signed_in(c)
    verifier = "pc-sync-verifier-1234567890-abcdefghij-0123"
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                             "code_challenge": _s256(verifier), "state": "xyz",
                                             "client_type": "pc-sync"}, follow_redirects=False)
    fields, _ = _to_consent(c, r)
    # no Origin, another origin, a cross-site fetch: refused
    assert c.post("/auth/client-login/consent", data=fields, follow_redirects=False).status_code == 403
    assert c.post("/auth/client-login/consent", data=fields, headers={"Origin": "https://evil.example"},
                  follow_redirects=False).status_code == 403
    assert c.post("/auth/client-login/consent", data=fields, headers={**ORIGIN, "Sec-Fetch-Site": "cross-site"},
                  follow_redirects=False).status_code == 403
    # another browser (no binding cookie) cannot use the id, a forged id is refused
    other = _client()
    _signed_in(other, "someone_else")
    assert other.post("/auth/client-login/consent", data=fields, headers=ORIGIN,
                      follow_redirects=False).status_code == 403
    assert c.post("/auth/client-login/consent", data={"id": "forged"}, headers=ORIGIN,
                  follow_redirects=False).status_code == 403
    assert _allow(c, fields, verifier)["state"] == ["xyz"]
    # single use: the same Allow cannot mint a second code
    assert c.post("/auth/client-login/consent", data=fields, headers=ORIGIN,
                  follow_redirects=False).status_code == 403


def test_f031_expired_consent_is_refused():
    _policy()
    c = _client()
    _signed_in(c)
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                             "code_challenge": _s256("v" * 43)}, follow_redirects=False)
    fields, _ = _to_consent(c, r)
    enterprise_tab._CONSENT[fields["id"]]["exp"] = time.time() - 1
    assert c.post("/auth/client-login/consent", data=fields, headers=ORIGIN,
                  follow_redirects=False).status_code == 403


def test_f031_oidc_loopback_sign_in_needs_the_users_allow(oidc_endpoint, monkeypatch):
    """The refuter's attack: a local program opens /auth/oidc/login with its own loopback port and challenge; with a
    live IdP session the browser reaches the callback without a click. No code may reach the port before Allow."""
    _oidc_policy()
    victim = _client("192.168.1.20")
    attacker_verifier = "attacker-verifier-0123456789-abcdefghijk-01"
    r = victim.get("/auth/oidc/login", params={"redirect_uri": "http://127.0.0.1:4444/cb",
                                               "code_challenge": _s256(attacker_verifier),
                                               "code_challenge_method": "S256", "state": "s"},
                   follow_redirects=False)
    assert r.status_code == 302
    st = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: {
        "issuer": "https://idp.example.com", "subject": "sub-v", "username": "victim", "groups": [], "email": "",
        "display_name": ""})
    r = victim.get("/auth/oidc/callback", params={"code": "idp-code", "state": st}, follow_redirects=False)
    fields, page = _to_consent(victim, r)
    assert "4444" in page.text and "victim" in page.text
    assert _allow(victim, fields, attacker_verifier, "127.0.0.1:4444")["state"] == ["s"]   # only after Allow


def test_f031_saml_loopback_sign_in_needs_the_users_allow(monkeypatch):
    """The SAML start PC sync and Android use: the ACS answers with the consent page, never the client's code."""
    _saml_policy()
    c = _client("192.168.1.20")
    verifier = "pc-sync-verifier-1234567890-abcdefghij-0123"
    r = c.get("/auth/saml/login", params={"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256(verifier),
                                          "code_challenge_method": "S256", "state": "pc-state"},
              follow_redirects=False)
    assert r.status_code == 302
    req_id = _saml_request_id(c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE))
    assert req_id
    monkeypatch.setattr(saml_auth, "process_acs_response", lambda resp, cfg: {
        "in_response_to": req_id, "issuer": "https://idp.example.com/entity", "subject": "alice@example.com",
        "username": "alice", "groups": [], "email": "", "display_name": "", "session_index": ""})
    relay = saml_auth.relay_state_for(c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE))
    r = c.post("/auth/saml/acs", data={"SAMLResponse": base64.b64encode(b"<x/>").decode(), "RelayState": relay},
               follow_redirects=False)
    fields, _ = _to_consent(c, r)
    assert _allow(c, fields, verifier)["state"] == ["pc-state"]


def test_f031_mfa_verify_of_a_client_sign_in_answers_the_consent_page():
    _policy(mfa_enabled=True)
    u = users.create_user("mfa_pc", "operator", password="correct-horse-battery-1")
    _, codes = enterprise_seal.enrol_totp(u["id"])
    verifier = "pc-sync-verifier-1234567890-abcdefghij-0123"
    c = _client()
    r1 = c.post(
        "/auth/login",
        headers={**ORIGIN, "Accept": "application/json"},
        json={
            "username": "mfa_pc",
            "password": "correct-horse-battery-1",
            "client_type": "pc-sync",
            "redirect_uri": "http://127.0.0.1:9999/cb",
            "code_challenge": _s256(verifier),
            "state": "m",
        },
    )
    assert r1.status_code == 200 and r1.json().get("mfa_token"), r1.text
    r = c.post(
        "/auth/mfa/verify",
        headers={**ORIGIN, "Accept": "application/json"},
        json={"mfa_token": r1.json()["mfa_token"], "code": codes.pop()},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "code" not in body and body["redirect_uri"].startswith("/auth/client-login/consent?")
    page = c.get(body["redirect_uri"])
    assert _allow(c, _form_fields(page.text), verifier)["state"] == ["m"]


def test_f031_no_route_issues_a_pkce_code_but_the_consent_post():
    src = (Path(enterprise_tab.__file__).parent / "routes_auth.py").read_text(encoding="utf-8")
    assert "async def consent_post" in src
    # PKCE code issuance in enterprise_tab happens only inside consent_post
    for marker in ("enterprise_pkce_create_local", "pkce_put_federated", "create_pkce_code"):
        if marker in src:
            pos = src.index(marker)
            assert src.rindex("async def ", 0, pos) == src.index("async def consent_post"), marker


# ---------- F-044: __Host- cookie names ----------

def _set_cookie_lines(r) -> list[str]:
    return r.headers.get_list("set-cookie")


def test_f044_session_and_sso_cookies_carry_the_host_prefix():
    assert sessions.SESSION_COOKIE == newnames.SESSION_COOKIE
    assert enterprise_tab._SSO_NONCE_COOKIE == newnames.SSO_NONCE_COOKIE
    _policy()
    users.create_user("cookie_user", "operator", password="correct-horse-battery-1")
    c = _client()
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "cookie_user", "password": "correct-horse-battery-1"})
    assert r.status_code == 200, r.text
    lines = [ln for ln in _set_cookie_lines(r) if ln.startswith(f"{newnames.SESSION_COOKIE}=")]
    assert lines, _set_cookie_lines(r)
    for ln in lines:
        low = ln.lower()
        assert "secure" in low and "path=/" in low and "domain=" not in low
    assert c.get("/auth/me").json()["authenticated"] is True
    # the old name is not read any more: a planted fk_session does not sign anyone in
    tok = c.cookies.get(sessions.SESSION_COOKIE)
    old = _client()
    old.cookies.set("fk_session", tok)
    assert old.get("/auth/me").json()["authenticated"] is False


def _saml_request_id(nonce: str) -> str:
    """The AuthnRequest ID a SAML start sent: the SSO cookie holds the pending sign-in's reference, and the page
    state under it holds the request id the IdP's InResponseTo must match."""
    return str(enterprise_tab._SSO_UI_META.get(nonce, {}).get("request_id") or "")


def _saml_policy() -> None:
    pol = _policy(saml_sso=True)
    pol["saml"].update({"sp_base_url": BASE, "idp_entity_id": "https://idp.example.com/entity",
                        "idp_sso_url": "https://idp.example.com/sso"})
    policy.save_policy(pol)


def _oidc_policy() -> None:
    pol = _policy(oidc_sso=True)
    pol["oidc"].update({"client_id": "fk-client", "issuer_url": "https://idp.example.com",
                        "redirect_uri": f"{BASE}/auth/oidc/callback"})
    policy.save_policy(pol)


@pytest.fixture
def oidc_endpoint(monkeypatch):
    """build_auth_url with a fixed authorization endpoint (no discovery over the network)."""
    real = oidc_auth.build_auth_url

    def fake(cfg, redirect_uri, **kw):
        return real({**cfg, "authorization_endpoint": "https://idp.example.com/auth"}, redirect_uri, **kw)
    monkeypatch.setattr(oidc_auth, "build_auth_url", fake)


def test_f044_sso_state_cookie_set_with_the_host_prefix(oidc_endpoint):
    _saml_policy()
    c = _client()
    r = c.get("/auth/saml/login", follow_redirects=False)
    assert r.status_code == 302, r.text
    lines = [ln for ln in _set_cookie_lines(r) if ln.startswith(f"{newnames.SSO_NONCE_COOKIE}=")]
    assert lines and all("secure" in ln.lower() and "path=/" in ln.lower() and "domain=" not in ln.lower() for ln in lines)
    _oidc_policy()
    r = c.get("/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 302, r.text
    assert any(ln.startswith(f"{newnames.SSO_NONCE_COOKIE}=") for ln in _set_cookie_lines(r))


def test_f044_no_reader_uses_the_old_cookie_names():
    root = Path(setup_page.__file__).resolve().parent
    hits = []
    for path in list(root.rglob("*.py")) + list(root.rglob("*.js")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"""["'](fk_session|fk_sso_nonce)["']""", text):
            hits.append(f"{path.relative_to(root)}: {m.group(0)}")
    assert hits == []


# ---------- F-051: a flood of starts never evicts another client's pending sign-in ----------

def _flood(path: str, params: dict | None = None) -> int:
    refused = 0
    for n in range(50):
        fake = _client(f"10.77.{n // 200}.{n % 200 + 1}")
        for _ in range(20):
            r = fake.get(path, params=params or {}, follow_redirects=False)
            assert r.status_code in (302, 429), r.text
            refused += r.status_code == 429
    return refused


def test_f051_saml_first_users_pending_login_survives_1000_starts_from_50_clients():
    _saml_policy()
    first = _client("192.168.1.20")
    verifier = "first-user-verifier-0123456789-abcdef-01234"
    r = first.get("/auth/saml/login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                              "code_challenge": _s256(verifier)}, follow_redirects=False)
    assert r.status_code == 302
    nonce = first.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    req_id = _saml_request_id(nonce)
    assert nonce and req_id
    _flood("/auth/saml/login", {"redirect_uri": "http://127.0.0.1:9998/cb", "code_challenge": _s256("x" * 43)})
    assert enterprise_tab._pop_sso_ui_meta(nonce).get("pkce") is not None     # its PKCE binding is still there
    assert saml_auth._consume_request_id(req_id, time.time()) is True   # and the ACS would still accept its reply


def test_f051_one_client_at_its_cap_is_refused_and_evicts_nobody():
    """Revision 5 §6.4 (caps): 20 pending sign-ins per client, refusing rather than evicting; the client's own
    oldest is no longer dropped to make room either."""
    _saml_policy()
    other = _client("192.168.1.21")
    other.get("/auth/saml/login", follow_redirects=False)
    other_id = _saml_request_id(other.cookies.get(enterprise_tab._SSO_NONCE_COOKIE))
    pol = policy.load_policy()
    pol["password"]["ip_rate_max"] = 1000
    policy.save_policy(pol)
    flooder = _client("10.88.0.1")
    ids, statuses = [], []
    for _ in range(saml_auth.MAX_PENDING_PER_CLIENT + 5):
        r = flooder.get("/auth/saml/login", follow_redirects=False)
        statuses.append(r.status_code)
        ids.append(_saml_request_id(flooder.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)))
    cap = saml_auth.MAX_PENDING_PER_CLIENT
    assert statuses == [302] * cap + [429] * 5                       # refused at the cap, never a 500
    assert ids[cap:] == [ids[cap - 1]] * 5                           # a refused start sets no new request
    now = time.time()
    assert saml_auth._consume_request_id(other_id, now) is True
    assert saml_auth._consume_request_id(ids[0], now) is True       # the flooder's own oldest was kept
    assert saml_auth._consume_request_id(ids[-1], now) is True


def test_f051_a_client_at_its_cap_is_refused_and_no_other_clients_flow_is_evicted(oidc_endpoint):
    """Revision 5 (pending sign-ins): 20 per client and 100 per IPv6 /64, refusing rather than evicting another
    client's flow; the 1000-entry store with eviction of the biggest holder's oldest is gone."""
    now = time.time()
    cap = oidc_auth.MAX_PENDING_PER_CLIENT
    oidc_auth._store_flow("first", "n", "v", "r", now, "first-user")
    for n in range(50 * cap):
        oidc_auth._store_flow(f"s{n}", "n", "v", "r", now + n * 1e-3, f"client-{n % 50}")
    with pytest.raises(oidc_auth.PendingLimit):                               # client-0 holds its 20: refused
        oidc_auth._store_flow("over", "n", "v", "r", now + 5, "client-0")
    oidc_auth._store_flow("late", "n", "v", "r", now + 5, "client-new")       # a newcomer still gets in
    assert oidc_auth._pop_flow("late", now) is not None
    assert oidc_auth._pop_flow("first", now) is not None
    assert oidc_auth._pop_flow("s0", now) is not None                         # the flooder's own oldest was kept
    assert oidc_auth._pop_flow("over", now) is None
    assert saml_auth.pending_victim([(1.0, "a", "x"), (2.0, "b", "y"), (3.0, "c", "y")], "z") == "b"
    # a tie with the caller: another top holder pays; only a caller that alone holds the most is refused
    assert saml_auth.pending_victim([(1.0, "a", "y"), (2.0, "b", "x"), (3.0, "c", "x"), (4.0, "d", "y")], "y") == "b"
    assert saml_auth.pending_victim([(1.0, "a", "x"), (2.0, "b", "y"), (3.0, "c", "y")], "y") is None


@pytest.mark.parametrize("flow", ["saml", "oidc"])
def test_f051_fifty_flooding_addresses_cannot_stop_a_new_sign_in(flow, oidc_endpoint):
    (_saml_policy if flow == "saml" else _oidc_policy)()
    path = f"/auth/{flow}/login"
    first = _client("192.168.1.20")
    assert first.get(path, follow_redirects=False).status_code == 302
    first_id = first.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    first_req = _saml_request_id(first_id) if flow == "saml" else ""
    refused = _flood(path)
    assert refused == 0
    newcomer = _client("192.168.1.77")
    assert newcomer.get(path, follow_redirects=False).status_code == 302
    if flow == "saml":
        assert saml_auth._consume_request_id(first_req, time.time()) is True
    else:
        assert oidc_auth._pop_flow(first_id, time.time()) is not None


def test_f051_an_ipv6_host_counts_once_per_64(pg_role_conn):
    _saml_policy()
    cfg = config.load()
    cfg.setdefault("web", {})["lan"] = ["192.168.0.0/16", "10.0.0.0/8", "fd00:1::/64"]
    config.save(cfg)
    first = _client("192.168.1.20")
    first.get("/auth/saml/login", follow_redirects=False)
    first_id = _saml_request_id(first.cookies.get(enterprise_tab._SSO_NONCE_COOKIE))
    statuses = []
    for n in range(50):
        fake = _client(f"fd00:1::{n + 1:x}")
        for _ in range(20):
            statuses.append(fake.get("/auth/saml/login", follow_redirects=False).status_code)
    # revision 5 §6.4 (caps): the /64 holds at most its network cap; past it a start is refused, never evicting
    assert set(statuses) <= {302, 429} and statuses.count(302) == pending_cap.MAX_PENDING_PER_NETWORK
    # the test reads the table itself as the superuser: no kit or helper role holds a grant on it (revision 5)
    with pg_role_conn("postgres") as conn:
        in_net = [
            str(row[0])
            for row in conn.execute(
                "SELECT client FROM federation.saml_request WHERE client LIKE 'fd00:1::%'"
            ).fetchall()
        ]
    assert len(in_net) <= pending_cap.MAX_PENDING_PER_NETWORK
    assert in_net and max(in_net.count(o) for o in set(in_net)) <= saml_auth.MAX_PENDING_PER_CLIENT
    assert _client("192.168.1.77").get("/auth/saml/login", follow_redirects=False).status_code == 302
    assert saml_auth._consume_request_id(first_id, time.time()) is True


def test_f051_oidc_first_users_callback_still_succeeds_after_the_flood(oidc_endpoint, monkeypatch):
    _oidc_policy()
    first = _client("192.168.1.20")
    r = first.get("/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 302
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    _flood("/auth/oidc/login")

    def exchange(code, st, cfg, **kw):
        flow = oidc_auth._pop_flow(st, time.time())      # the real single-use state the IdP reply is checked against
        if flow is None:
            raise oidc_auth.OidcError("invalid or expired OIDC state")
        return {"issuer": "https://idp.example.com", "subject": "sub-1", "username": "first_user", "groups": [],
                "email": "", "display_name": ""}
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", exchange)
    r = first.get("/auth/oidc/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 302, r.text
    assert any(ln.startswith(f"{sessions.SESSION_COOKIE}=") for ln in _set_cookie_lines(r))


# ---------- F-057: OIDC replies say nothing of the IdP's answer ----------

def test_f057_oidc_errors_reply_a_fixed_message_and_a_reference(monkeypatch, caplog):
    _oidc_policy()
    detail = "token endpoint said: invalid_client for client fk-client at https://idp.internal.example/token"

    def boom(*a, **k):
        raise oidc_auth.OidcError(detail)
    monkeypatch.setattr(oidc_auth, "build_auth_url", boom)
    c = _client()
    caplog.set_level(logging.WARNING)
    r = c.get("/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 400
    body = r.json()
    assert "idp.internal.example" not in r.text and "invalid_client" not in r.text
    assert re.fullmatch(r"[0-9a-f]{12}", body["ref"])
    assert any(body["ref"] in rec.getMessage() and detail in rec.getMessage() for rec in caplog.records)

    monkeypatch.setattr(oidc_auth, "build_auth_url", lambda cfg, redirect_uri, **kw: (
        "https://idp.example.com/auth?x=1", {"state": "st-1"}))
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", boom)
    r = c.get("/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 302
    r = c.get("/auth/oidc/callback", params={"code": "c", "state": "st-1"}, follow_redirects=False)
    assert r.status_code == 401
    assert "idp.internal.example" not in r.text and "invalid_client" not in r.text
    assert r.json()["error"] == "OIDC authentication failed" and r.json()["ref"]


# ---------- F-058: SAML group rules saved; the Android callback allowed with S256 ----------

def test_f058_saml_save_stores_group_rules():
    _policy()
    users.create_user("saml_admin", "administrator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.seal_local_browser_session("saml_admin", "correct-horse-battery-1")
    c = _client()
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    rules = [{"group": "hub-ops", "role": "operator"}, {"group": "hub-viewers", "role": "viewer"}]
    r = c.post("/setup/api/enterprise/saml", headers=ORIGIN, json={"group_rules": rules})
    assert r.status_code == 200, r.text
    assert policy.load_policy()["saml"]["group_rules"] == rules


def test_f058_android_callback_allowed_only_exactly_and_with_s256():
    app = "spoolwarden://auth/callback"
    assert enterprise_tab._safe_redirect_uri(app, "S256") is True
    assert enterprise_tab._safe_redirect_uri(app) is False
    assert enterprise_tab._safe_redirect_uri(app, "plain") is False
    assert enterprise_tab._safe_redirect_uri(app + "?x=1", "S256") is False
    assert enterprise_tab._safe_redirect_uri("spoolwarden://auth/callbackx", "S256") is False
    assert enterprise_tab._safe_redirect_uri("spoolwarden://evil/callback", "S256") is False
    assert enterprise_tab._safe_redirect_uri("http://127.0.0.1:8080/cb") is True


def test_f058_android_saml_sign_in_starts_and_its_code_reaches_the_app():
    _saml_policy()
    c = _client("192.168.1.40")
    verifier = "android-verifier-0123456789-abcdefghijk-012"
    params = {"redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256(verifier), "state": "st-app"}
    assert c.get("/auth/saml/login", params=params, follow_redirects=False).status_code == 400
    r = c.get("/auth/saml/login", params={**params, "code_challenge_method": "S256"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://idp.example.com/sso")
    req_id = c.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    assert enterprise_tab._pop_sso_ui_meta(req_id)["pkce"] == {
        "redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256(verifier), "state": "st-app",
        "client_type": "client"}
