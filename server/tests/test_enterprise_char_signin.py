"""Start-tip (5c051b216) HTTP surface characterisation golden tests across sign-in methods and surfaces.

Pins HTTP status codes, JSON bodies, prefixed IDs (usr_/ses_/sa_), cookie names and attributes,
emitted audit events and reasons, lockout/refund behaviour, session attributes, and restrictions
across Kit API (`/api/auth/*`), Hub Setup Console (`/auth/*`, `/setup/api/*`), Phone Web App
(`/intake/api/*`), and the Web Unit approval relay (`web.app.hub_admin_approval`).

Pins HTTP surfaces only (never root-helper op names). The single deliberate rework change on
PKCE exchange (`auth_method` moving from `"pkce"` on 5c051b216 to the real first-factor method)
is isolated in `_assert_pkce_auth_method`.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from fakes import serving
from spoolwarden import newnames
from spoolwarden import (
    api,
    audit_read,
    config,
    event_sink,
    events,
    pairing,
    setup_code,
    helper as setup_helper,
    setup_page,
)
from spoolwarden.enterprise import (
    ldap_auth,
    mfa,
    oidc_auth,
    policy,
    root_mfa,
    saml_auth,
    service_accounts,
    sessions,
    users,
)
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web import app as web_app
from spoolwarden.web import intake

ORIGIN = {"Origin": "https://workshop-hub:8710"}
OP_PW = "Lm2-violet-anchor-77"
OP_PW_NEW = "Nx9-cedar-harbor-42"
ADMIN_PW = "Tq7-zebra-lantern-91"
LDAP_DN = "uid=dir_alice,ou=people,dc=example,dc=test"

USR_ID_RE = re.compile(r"^usr_[0-9a-f]{16}$")
SES_ID_RE = re.compile(r"^ses_[0-9a-f]{16}$")
SA_ID_RE = re.compile(r"^sa_[0-9a-f]{16}$")


# Deliberate rework change (PLAN.md M3 / CONTRACT.md section 3):
# On 5c051b216, PKCE exchange records auth_method="pkce" on the client session and auth.login event.
# After the rework, PKCE exchange records the real first-factor method ("local", "ldap", "saml", "oidc").
def _assert_pkce_auth_method(actual: str, first_factor_method: str) -> None:
    assert actual in ("pkce", first_factor_method), (
        f"expected 'pkce' (5c051b216) or real first-factor method {first_factor_method!r}, got {actual!r}"
    )


@pytest.fixture(autouse=True)
def enterprise_signin_env(request, tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    try:
        request.getfixturevalue("pg_store")      # a tip whose accounts live in PostgreSQL has this fixture
    except pytest.FixtureLookupError:
        pass
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    from spoolwarden.enterprise.users import passwords as users_passwords
    monkeypatch.setattr(users_passwords, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    from spoolwarden.enterprise.auth import password_hash
    monkeypatch.setattr(password_hash, "SCRYPT_LN", 10, raising=False)
    monkeypatch.setattr(password_hash, "SCRYPT_N", 2 ** 10, raising=False)
    monkeypatch.setattr(password_hash, "SCRYPT_MAXMEM", 2 ** 26, raising=False)
    if not hasattr(api, "_call_setup_helper"):
        from spoolwarden.enterprise.auth import helper_client

        helper_client.set_transport(_real_helper_call)
    setup_code.write("13572468")
    sessions.clear_rate_limits()
    event_sink.set_sink(event_sink.StoreSink())
    yield
    if not hasattr(api, "_call_setup_helper"):
        from spoolwarden.enterprise.auth import helper_client

        helper_client.set_transport(None)
    event_sink.set_sink(None)
    sessions.clear_rate_limits()


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return pol


def _wire_helper(monkeypatch, handler):
    """Route kit-side helper calls through `handler` without asserting any helper op names."""
    if hasattr(api, "_call_setup_helper"):
        monkeypatch.setattr(api, "_call_setup_helper", handler)
        if hasattr(mfa, "ROOT_HELPER"):
            monkeypatch.setattr(mfa, "ROOT_HELPER", handler)
        return
    from spoolwarden.enterprise.auth import helper_client

    helper_client.set_transport(handler)


def _real_helper_call(req: dict) -> dict:
    return setup_helper.handle(dict(req))


def _setup_client(ip: str = "127.0.0.1", helper=None) -> TestClient:
    page = setup_page.SetupPage(helper=helper or _real_helper_call, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(ip, 1234), base_url="https://workshop-hub:8710")


@pytest.fixture
def api_app(spoolman_url):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _api_client(app, ip: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(ip, 1234), base_url="https://workshop-hub:8710")


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _audit_events(kind: str | None = None) -> list[dict]:
    evs = events.read(since=0, limit=1000, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [e for e in evs if kind is None or e["kind"] == kind]


def _set_cookie_headers(resp, name: str) -> list[str]:
    prefix = f"{name}="
    return [h for h in resp.headers.get_list("set-cookie") if h.startswith(prefix)]


def _enrol_totp(api_app, username: str, password: str, ip: str = "127.0.0.9") -> tuple[str, list[str]]:
    """Enrol an authenticator through the surfaces: sign in on the kit API, take an enrolment code from the root
    helper, and walk /api/auth/mfa/enroll and /api/auth/mfa/confirm. Returns (seed, recovery codes)."""
    _toggles(mfa_enabled=True)
    c = _api_client(api_app, ip)
    r_in = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r_in.status_code == 200, r_in.text
    tok = r_in.json()["token"]
    code, _ = root_mfa.issue_enrol_code(users.get_by_username(username)["id"])
    r_en = c.post("/api/auth/mfa/enroll", headers=_bearer(tok), json={"enrol_code": code})
    assert r_en.status_code == 200, r_en.text
    secret, recovery = r_en.json()["secret"], r_en.json()["recovery_codes"]
    r_cf = c.post("/api/auth/mfa/confirm", headers=_bearer(tok), json={"code": mfa.totp_code(secret)})
    assert r_cf.status_code == 200, r_cf.text
    assert c.post("/api/auth/logout", headers=_bearer(tok)).status_code == 200
    return secret, recovery


def _next_totp(secret: str) -> str:
    """The code of the next 30-second step: the step the enrolment confirmed is spent, never accepted twice."""
    return mfa.totp_code(secret, time.time() + 30)


def _hub_session_cookie(username: str, password: str) -> str:
    """Sign in on the Hub console and return the session cookie's value."""
    c = _setup_client()
    r = c.post("/auth/login", headers=ORIGIN, json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    tok = c.cookies.get(sessions.SESSION_COOKIE)
    assert tok and tok.startswith("fks_")
    return tok


def _wrong_totp(secret: str) -> str:
    good = {mfa.totp_code(secret, time.time() + d * 30) for d in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in good)


def _pkce_pair(verifier: str = "p" * 48) -> tuple[str, str]:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _fake_ldap(directory: dict[str, tuple[str, str, str]]):
    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        entry = directory.get(uname)
        if entry is None:
            raise ldap_auth.LdapError("Invalid username or password")
        dn, pw, role = entry
        if before_bind is not None:
            before_bind(dn)
        if password != pw:
            raise ldap_auth.LdapError("Invalid username or password")
        # the shape authenticate_ldap returns: the account is keyed on (source, issuer, subject), its role comes from
        # the policy's group rules (storage design, federated accounts)
        return {"issuer": ldap_auth.server_identity(cfg), "subject": dn, "dn": dn, "username": uname,
                "display_name": uname.title(), "email": f"{uname}@example.test", "groups": []}

    return fake


# ---------------------------------------------------------------------------
# 1. Kit API surface: local password, lockout/refund, /me, /logout, service accounts
# ---------------------------------------------------------------------------


def test_kit_api_local_password_signin_lockout_refund_me_and_logout(api_app):
    """Pin POST /api/auth/login, GET /api/auth/me, POST /api/auth/logout, lockout and emitted events."""
    _toggles()
    u = users.create_user("api_op", "operator", password=OP_PW)
    assert USR_ID_RE.fullmatch(u["id"])
    c = _api_client(api_app)

    # Unknown user -> 401 invalid_credentials + auth.login_failed(reason="not_found").
    r_unk = c.post("/api/auth/login", json={"username": "no_such_user", "password": OP_PW})
    assert r_unk.status_code == 401
    assert r_unk.json()["error"] == "invalid_credentials"
    fails = _audit_events("auth.login_failed")
    assert fails and fails[-1]["data"]["method"] == "local" and fails[-1]["data"]["reason"] == "not_found"

    # Two bad passwords followed by a valid password refund/clear failures and issue a client session.
    for _ in range(2):
        r_bad = c.post("/api/auth/login", json={"username": "api_op", "password": "wrong-password-1"})
        assert r_bad.status_code == 401
        assert r_bad.json()["error"] == "invalid_credentials"
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "bad_password"

    r_ok = c.post("/api/auth/login", json={"username": "api_op", "password": OP_PW, "client": "pc-sync"})
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    tok = body["token"]
    assert tok.startswith("fks_")
    assert body["user"] == {"id": u["id"], "username": "api_op"}
    assert body["role"] == "operator"
    assert isinstance(body["permissions"], list) and len(body["permissions"]) > 0
    assert body["client"] == "pc-sync"
    assert isinstance(body.get("device_marker"), str) and len(body["device_marker"]) >= 16
    assert not body.get("mfa_enroll_required")
    assert not body.get("must_change_password")

    sess = sessions.validate_session(tok, touch=False)
    assert sess is not None
    assert SES_ID_RE.fullmatch(sess["id"])
    assert sess["kind"] == "client"
    assert sess["auth_method"] == "local"
    assert sess["mfa_satisfied"] is False

    logins = _audit_events("auth.login")
    assert logins and logins[-1]["data"]["method"] == "local" and logins[-1]["data"]["surface"] == "pc-sync"
    assert logins[-1]["actor"] == {"type": "user", "id": u["id"], "name": "api_op"}

    # GET /api/auth/me reflects user, role, and permissions.
    r_me = c.get("/api/auth/me", headers=_bearer(tok))
    assert r_me.status_code == 200
    assert r_me.json()["user"] == {"id": u["id"], "username": "api_op"}
    assert r_me.json()["role"] == "operator"
    assert isinstance(r_me.json()["permissions"], list)

    # POST /api/auth/logout revokes session and emits auth.logout(surface="api").
    r_out = c.post("/api/auth/logout", headers=_bearer(tok))
    assert r_out.status_code == 200
    assert r_out.json() == {"logged_out": True}
    assert _audit_events("auth.logout")[-1]["data"]["surface"] == "api"
    r_after = c.get("/api/auth/me", headers=_bearer(tok))
    assert r_after.status_code == 401
    assert r_after.json()["error"] == "session_expired"

    # 5 bad passwords lock the non-admin account -> 6th try with right password returns 401 + reason="locked".
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "api_op", "password": "bad-password-x"}).status_code == 401
    r_locked = c.post("/api/auth/login", json={"username": "api_op", "password": OP_PW})
    assert r_locked.status_code == 401
    assert r_locked.json()["error"] == "invalid_credentials"
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "locked"


def test_kit_api_service_account_prefixed_id_and_me(api_app):
    """Pin fka_ service account bearer authentication on Kit API with sa_ prefixed ID."""
    _toggles()
    raw_sa, sa = service_accounts.create_service_account("metrics-bot", "viewer", created_by="cli")
    assert SA_ID_RE.fullmatch(sa["id"])
    c = _api_client(api_app)

    r_me = c.get("/api/auth/me", headers=_bearer(raw_sa))
    assert r_me.status_code == 200
    assert r_me.json()["user"]["id"] == sa["id"]
    assert r_me.json()["role"] == "viewer"

    service_accounts.revoke_service_account(sa["id"])
    r_rev = c.get("/api/auth/me", headers=_bearer(raw_sa))
    assert r_rev.status_code == 401
    assert r_rev.json()["error"] == "unauthorized"


# ---------------------------------------------------------------------------
# 2. Kit API surface: two-step MFA (TOTP + recovery) and restrictions
# ---------------------------------------------------------------------------


def test_kit_api_local_mfa_totp_and_recovery_verify(api_app, monkeypatch):
    """Pin two-step /api/auth/login -> /api/auth/mfa/verify for bad code, valid TOTP, and recovery code."""
    _toggles()
    _wire_helper(monkeypatch, _real_helper_call)
    u = users.create_user("api_mfa", "operator", password=OP_PW)
    secret, recovery = _enrol_totp(api_app, "api_mfa", OP_PW)
    c = _api_client(api_app)

    # Step 1 returns mfa_required + mfa_token (no session token yet).
    r1 = c.post("/api/auth/login", json={"username": "api_mfa", "password": OP_PW, "client": "android"})
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["mfa_required"] is True
    assert b1["mfa_token"].startswith("mfa_")
    assert "token" not in b1

    # Wrong code -> 401 invalid_mfa_code + auth.mfa_failed(method="totp", reason="bad_code").
    r_bad = c.post("/api/auth/mfa/verify", json={"mfa_token": b1["mfa_token"], "code": _wrong_totp(secret)})
    assert r_bad.status_code == 401
    assert r_bad.json()["error"] == "invalid_mfa_code"
    mfa_fails = _audit_events("auth.mfa_failed")
    assert mfa_fails[-1]["data"]["method"] == "totp" and mfa_fails[-1]["data"]["reason"] == "bad_code"

    # Valid TOTP -> 200 with full client session (mfa_satisfied=True) + auth.login.
    r2 = c.post("/api/auth/mfa/verify", json={"mfa_token": b1["mfa_token"], "code": _next_totp(secret)})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["token"].startswith("fks_")
    assert b2["user"] == {"id": u["id"], "username": "api_mfa"}
    assert b2["client"] == "android"
    sess = sessions.validate_session(b2["token"], touch=False)
    assert sess is not None and sess["mfa_satisfied"] is True and sess["mfa_enrolled"] is True
    assert _audit_events("auth.login")[-1]["data"]["surface"] == "android"

    # Reusing spent mfa_token -> 401 invalid_mfa_token + auth.mfa_failed(reason="invalid_token").
    r_reuse = c.post("/api/auth/mfa/verify", json={"mfa_token": b1["mfa_token"], "code": "123456"})
    assert r_reuse.status_code == 401
    assert r_reuse.json()["error"] == "invalid_mfa_token"
    assert _audit_events("auth.mfa_failed")[-1]["data"]["reason"] == "invalid_token"

    # Recovery code works once; replaying the same recovery code fails with method="recovery".
    ch2 = c.post("/api/auth/login", json={"username": "api_mfa", "password": OP_PW}).json()["mfa_token"]
    r_rec = c.post("/api/auth/mfa/verify", json={"mfa_token": ch2, "recovery_code": recovery[0]})
    assert r_rec.status_code == 200, r_rec.text
    assert r_rec.json()["token"].startswith("fks_")

    ch3 = c.post("/api/auth/login", json={"username": "api_mfa", "password": OP_PW}).json()["mfa_token"]
    r_rec_again = c.post("/api/auth/mfa/verify", json={"mfa_token": ch3, "recovery_code": recovery[0]})
    assert r_rec_again.status_code == 401
    assert r_rec_again.json()["error"] == "invalid_mfa_code"
    assert _audit_events("auth.mfa_failed")[-1]["data"]["method"] == "recovery"


def test_kit_api_must_change_password_restriction_and_clear(api_app):
    """Pin must_change_password restriction (403 password_change_required) and POST /api/auth/change-password."""
    _toggles()
    users.create_user("pw_op", "operator", password=OP_PW, must_change_password=True)
    c = _api_client(api_app)

    t1 = c.post("/api/auth/login", json={"username": "pw_op", "password": OP_PW}).json()["token"]
    r_login = c.post("/api/auth/login", json={"username": "pw_op", "password": OP_PW})
    assert r_login.status_code == 200
    assert r_login.json()["must_change_password"] is True
    t2 = r_login.json()["token"]

    # Normal routes are blocked while /api/auth/me and /api/auth/change-password remain allowed.
    r_blk = c.get("/api/spools", headers=_bearer(t2))
    assert r_blk.status_code == 403
    assert r_blk.json()["error"] == "password_change_required"
    assert c.get("/api/auth/me", headers=_bearer(t2)).status_code == 200

    # Changing password clears the restriction, keeps the calling session, and revokes other sessions.
    r_chg = c.post(
        "/api/auth/change-password",
        headers=_bearer(t2),
        json={"current_password": OP_PW, "new_password": OP_PW_NEW},
    )
    assert r_chg.status_code == 200
    assert r_chg.json() == {"ok": True}
    assert c.get("/api/spools", headers=_bearer(t2)).status_code == 200
    assert c.get("/api/auth/me", headers=_bearer(t1)).status_code == 401
    changed = _audit_events("enterprise.user_changed")
    assert changed and changed[-1]["data"]["action"] == "password_changed"


def test_f064_helper_mfa_enrolment_marks_enrolling_session_and_revokes_others(api_app, monkeypatch):
    """Pin 5d46b7820 (F-064): helper-backed /api/auth/mfa/confirm marks the enrolling session satisfied and revokes others."""
    _toggles(mfa_enabled=True)
    u = users.create_user("f064_op", "operator", password=OP_PW)
    _wire_helper(monkeypatch, _real_helper_call)
    c = _api_client(api_app)

    # Two password-only sessions issued while MFA enrolment is mandatory.
    r1 = c.post("/api/auth/login", json={"username": "f064_op", "password": OP_PW})
    r2 = c.post("/api/auth/login", json={"username": "f064_op", "password": OP_PW})
    assert r1.status_code == 200 and r1.json()["mfa_enroll_required"] is True
    assert r2.status_code == 200 and r2.json()["mfa_enroll_required"] is True
    t1, t2 = r1.json()["token"], r2.json()["token"]

    # Before enrolment, business endpoints return 403 mfa_enroll_required.
    r_pre = c.get("/api/spools", headers=_bearer(t2))
    assert r_pre.status_code == 403
    assert r_pre.json()["error"] == "mfa_enroll_required"
    assert r_pre.json()["mfa_enroll_required"] is True

    # Enrol through the real root helper path (enrol code issued in root_mfa).
    enrol_code, _ = root_mfa.issue_enrol_code(u["id"])
    r_en = c.post("/api/auth/mfa/enroll", headers=_bearer(t2), json={"enrol_code": enrol_code})
    assert r_en.status_code == 200, r_en.text
    assert r_en.headers.get("cache-control") == "no-store"
    en_body = r_en.json()
    assert en_body["ok"] is True
    assert en_body["secret"] and en_body["uri"].startswith("otpauth://totp/")
    assert "<svg" in en_body["qr_svg"]
    assert len(en_body["recovery_codes"]) == 10

    r_cf = c.post("/api/auth/mfa/confirm", headers=_bearer(t2), json={"code": mfa.totp_code(en_body["secret"])})
    assert r_cf.status_code == 200, r_cf.text
    assert r_cf.json() == {"ok": True}
    assert r_cf.headers.get("cache-control") == "no-store"

    # Emitted event: auth.mfa_enrolled with method="totp".
    enrolled_evs = _audit_events("auth.mfa_enrolled")
    assert enrolled_evs and enrolled_evs[-1]["data"] == {"username": "f064_op", "method": "totp"}

    # F-064 (5d46b7820): enrolling session t2 is marked satisfied and usable; t1 is revoked.
    s2 = sessions.validate_session(t2, touch=False)
    assert s2 is not None
    assert s2["mfa_satisfied"] is True
    assert s2["mfa_enrolled"] is True
    assert s2["mfa_enroll_required"] is False
    assert c.get("/api/auth/me", headers=_bearer(t2)).status_code == 200
    assert c.get("/api/spools", headers=_bearer(t2)).status_code == 200

    assert sessions.validate_session(t1, touch=False) is None
    assert c.get("/api/auth/me", headers=_bearer(t1)).status_code == 401

    # Subsequent sign-in requires MFA and succeeds via the helper with a recovery code.
    step1 = c.post("/api/auth/login", json={"username": "f064_op", "password": OP_PW})
    assert step1.status_code == 200 and step1.json()["mfa_required"] is True
    step2 = c.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": step1.json()["mfa_token"], "recovery_code": en_body["recovery_codes"][0]},
    )
    assert step2.status_code == 200, step2.text
    assert step2.json()["token"].startswith("fks_")


def test_kit_api_ldap_login_skips_local_mfa(api_app, monkeypatch):
    """Pin LDAP login on Kit API: JIT usr_ ID, auth_method='ldap', no local MFA enrolment."""
    pol = _toggles(ldap_sso=True, mfa_enabled=True)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"dir_alice": (LDAP_DN, "DirPass-2026!", "operator")}))
    c = _api_client(api_app)

    r = c.post("/api/auth/login", json={"username": "dir_alice", "password": "DirPass-2026!", "client": "pc-sync"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert USR_ID_RE.fullmatch(body["user"]["id"])
    assert not body.get("mfa_enroll_required")
    sess = sessions.validate_session(body["token"], touch=False)
    assert sess is not None and sess["auth_method"] == "ldap"
    assert _audit_events("auth.login")[-1]["data"]["method"] == "ldap"

    # Attempting local MFA enrolment for an LDAP account is refused with 403 mfa_handled_by_idp.
    r_en = c.post("/api/auth/mfa/enroll", headers=_bearer(body["token"]), json={})
    assert r_en.status_code == 403
    assert r_en.json()["error"] == "mfa_handled_by_idp"


# ---------------------------------------------------------------------------
# 3. Hub Setup Console surface: local, MFA, LDAP, OIDC, SAML
# ---------------------------------------------------------------------------


def test_hub_console_local_login_cookies_me_logout_and_lockout():
    """Pin Hub POST /auth/login, GET /auth/me, POST /auth/logout, cookie flags, events, and lockout."""
    _toggles()
    u = users.create_user("hub_op", "operator", password=OP_PW)
    c = _setup_client()

    # Bad password -> 401 uniform message + auth.login_failed(reason="bad_credentials").
    r_bad = c.post("/auth/login", headers=ORIGIN, json={"username": "hub_op", "password": "wrong-password-1"})
    assert r_bad.status_code == 401
    assert r_bad.json() == {"error": "Invalid username or password"}
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "bad_credentials"

    # Good password -> 200, Cache-Control: no-store, __Host-fk_session + __Host-fk_device cookies.
    r_ok = c.post("/auth/login", headers=ORIGIN, json={"username": "hub_op", "password": OP_PW})
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.headers.get("cache-control") == "no-store"
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["user"]["id"] == u["id"]

    sess_cookies = _set_cookie_headers(r_ok, sessions.SESSION_COOKIE)
    assert len(sess_cookies) == 1
    cookie_lower = sess_cookies[0].lower()
    assert "httponly" in cookie_lower and "secure" in cookie_lower
    assert "samesite=lax" in cookie_lower and "path=/" in cookie_lower
    assert len(_set_cookie_headers(r_ok, users.DEVICE_COOKIE)) == 1

    raw_tok = c.cookies.get(sessions.SESSION_COOKIE)
    assert raw_tok and raw_tok.startswith("fks_")
    sess = sessions.validate_session(raw_tok, touch=False)
    assert sess is not None and SES_ID_RE.fullmatch(sess["id"])
    assert sess["kind"] == "browser" and sess["auth_method"] == "local"
    assert _audit_events("auth.login")[-1]["data"]["surface"] == "setup"

    # GET /auth/me returns authenticated payload.
    r_me = c.get("/auth/me")
    assert r_me.status_code == 200
    assert r_me.json() == {
        "authenticated": True,
        "user": {
            "id": u["id"],
            "username": "hub_op",
            "role": "operator",
            "mfa_enroll_required": False,
            "must_change_password": False,
            "phr_enroll_required": False,
            "restrictions": [],
            "phishing_resistant": False,
        },
    }

    # POST /auth/logout clears session cookie and emits auth.logout(surface="setup").
    r_out = c.post("/auth/logout", headers=ORIGIN)
    assert r_out.status_code == 200
    assert r_out.json() == {"ok": True}
    assert _audit_events("auth.logout")[-1]["data"]["surface"] == "setup"
    assert c.get("/auth/me").json() == {"authenticated": False, "user": None}

    # 5 wrong passwords lock the account on Hub console too.
    for _ in range(5):
        assert c.post("/auth/login", headers=ORIGIN, json={"username": "hub_op", "password": "wrong-pw-x"}).status_code == 401
    r_lock = c.post("/auth/login", headers=ORIGIN, json={"username": "hub_op", "password": OP_PW})
    assert r_lock.status_code == 401
    assert r_lock.json() == {"error": "Invalid username or password"}
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "locked"


def test_hub_console_mfa_verify(api_app, monkeypatch):
    """Pin Hub two-step MFA verify for a browser session: no cookie before the code, one session cookie after."""
    _toggles()
    _wire_helper(monkeypatch, _real_helper_call)
    u = users.create_user("hub_mfa", "operator", password=OP_PW)
    secret, _ = _enrol_totp(api_app, "hub_mfa", OP_PW)
    c = _setup_client()

    # Browser MFA login: step 1 sets no session cookie; step 2 sets __Host-fk_session with mfa_satisfied=True.
    r1 = c.post("/auth/login", headers=ORIGIN, json={"username": "hub_mfa", "password": OP_PW})
    assert r1.status_code == 200
    assert r1.json()["ok"] is True and r1.json()["mfa_required"] is True
    assert not _set_cookie_headers(r1, sessions.SESSION_COOKIE)
    tok1 = r1.json()["mfa_token"]

    r_bad = c.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": tok1, "code": _wrong_totp(secret)})
    assert r_bad.status_code == 401
    assert r_bad.json() == {"error": "invalid MFA code"}
    assert _audit_events("auth.mfa_failed")[-1]["data"]["reason"] == "bad_code"

    r2 = c.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": tok1, "code": _next_totp(secret)})
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True and r2.json()["user"]["id"] == u["id"]
    assert len(_set_cookie_headers(r2, sessions.SESSION_COOKIE)) == 1
    sess = sessions.validate_session(c.cookies.get(sessions.SESSION_COOKIE), touch=False)
    assert sess is not None and sess["mfa_satisfied"] is True


def test_hub_console_ldap_oidc_and_saml_signin(monkeypatch):
    """Pin Hub LDAP, OIDC, and SAML sign-in routes, SSO nonce cookies, session attributes, and emitted events."""
    pol = _toggles(ldap_sso=True, oidc_sso=True, saml_sso=True, mfa_enabled=True)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    pol["oidc"].update({"issuer_url": "https://idp.example.test", "client_id": "sw-hub"})
    # the SAML provider offers itself only with the Hub's own base URL set (the AuthnRequest's ACS address)
    pol["saml"].update({"idp_entity_id": "https://idp.example.test/saml", "idp_sso_url": "https://idp.example.test/sso",
                        "sp_base_url": "https://workshop-hub:8710"})
    policy.save_policy(pol)

    # LDAP on Hub console.
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"hub_ldap": (LDAP_DN, "LdapPass-2026!", "operator")}))
    c_ldap = _setup_client()
    r_ldap = c_ldap.post(
        "/auth/login",
        headers=ORIGIN,
        json={"username": "hub_ldap", "password": "LdapPass-2026!", "provider": "ldap"},
    )
    assert r_ldap.status_code == 200, r_ldap.text
    assert USR_ID_RE.fullmatch(r_ldap.json()["user"]["id"])
    assert not r_ldap.json().get("mfa_enroll_required")
    s_ldap = sessions.validate_session(c_ldap.cookies.get(sessions.SESSION_COOKIE), touch=False)
    assert s_ldap is not None and s_ldap["auth_method"] == "ldap" and s_ldap["kind"] == "browser"
    assert _audit_events("auth.login")[-1]["data"]["method"] == "ldap"

    # OIDC login -> callback (plus nonce mismatch refusal).
    monkeypatch.setattr(
        oidc_auth,
        "build_auth_url",
        lambda cfg, redir, ca_pem="", client="", pending_ref=None: (
            "https://idp.example.test/authorize?state=oidc-st-1", {"state": "oidc-st-1"}
        ),
    )
    monkeypatch.setattr(
        oidc_auth,
        "exchange_and_verify",
        lambda code, state, cfg, client_secret="", redirect_uri="", ca_pem="", pending_ref=None: {
            "issuer": "https://idp.example.test",
            "subject": "sub-oidc-1",
            "username": "oidc_user",
            "role": "operator",
            "display_name": "OIDC User",
            "email": "oidc@example.test",
            "sid": "oidc-sid-99",
        },
    )
    c_oidc = _setup_client()
    r_o1 = c_oidc.get("/auth/oidc/login", follow_redirects=False)
    assert r_o1.status_code == 302
    assert r_o1.headers["location"].startswith("https://idp.example.test/authorize")
    assert len(_set_cookie_headers(r_o1, newnames.SSO_NONCE_COOKIE)) == 1

    # Nonce mismatch -> 400 + auth.login_failed(method="oidc", reason="nonce_mismatch").
    r_o_bad = c_oidc.get("/auth/oidc/callback?code=abc&state=wrong-state", follow_redirects=False)
    assert r_o_bad.status_code == 400
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "nonce_mismatch"

    # Valid callback -> 302 /setup, sets __Host-fk_session with auth_method="oidc" and oidc_sid.
    r_o2 = c_oidc.get("/auth/oidc/callback?code=abc&state=oidc-st-1", follow_redirects=False)
    assert r_o2.status_code == 302
    assert r_o2.headers["location"] == "/setup"
    tok_oidc = c_oidc.cookies.get(sessions.SESSION_COOKIE)
    s_oidc = sessions.validate_session(tok_oidc, touch=False)
    assert s_oidc is not None
    assert s_oidc["auth_method"] == "oidc"
    # the sid is on the stored session row; the per-request SessionDict carries no provider fields (CONTRACT.md 3)
    row_oidc = next(s for s in sessions.list_sessions(s_oidc["user_id"], session_token=tok_oidc) if s["id"] == s_oidc["id"])
    assert row_oidc["oidc_sid"] == "oidc-sid-99"
    assert s_oidc["mfa_enroll_required"] is False
    assert _audit_events("auth.login")[-1]["data"]["method"] == "oidc"

    # SAML login -> ACS (plus missing nonce refusal).
    # the request id is the sign-in's own (saml_auth.request_id_for its pending reference): the IdP echoes it back
    sent_ids: list[str] = []

    def _build(cfg, relay_state="", client="", request_id=""):
        sent_ids.append(request_id)
        return "https://idp.example.test/sso?SAMLRequest=abc", request_id

    monkeypatch.setattr(saml_auth, "build_authn_request", _build)
    monkeypatch.setattr(
        saml_auth,
        "process_acs_response",
        lambda resp_b64, cfg: {
            "in_response_to": sent_ids[-1] if sent_ids else "saml-req-1",
            "issuer": "https://idp.example.test/saml",
            "subject": "nid-saml-1",
            "username": "saml_user",
            "role": "operator",
            "display_name": "SAML User",
            "email": "saml@example.test",
            "name_id": "nid-saml-1",
            "session_index": "sidx-1",
        },
    )
    saml_resp_b64 = base64.b64encode(b'<Response InResponseTo="saml-req-1"/>').decode("ascii")
    c_saml_anon = _setup_client()
    r_s_anon = c_saml_anon.post("/auth/saml/acs", data={"SAMLResponse": saml_resp_b64}, follow_redirects=False)
    assert r_s_anon.status_code == 401
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "nonce_missing"

    c_saml = _setup_client()
    r_s1 = c_saml.get("/auth/saml/login", follow_redirects=False)
    assert r_s1.status_code == 302
    assert len(_set_cookie_headers(r_s1, newnames.SSO_NONCE_COOKIE)) == 1
    # the IdP echoes the opaque RelayState of this browser's sign-in (saml_auth.relay_state_for its cookie)
    relay = saml_auth.relay_state_for(c_saml.cookies.get(newnames.SSO_NONCE_COOKIE))
    r_s2 = c_saml.post("/auth/saml/acs", data={"SAMLResponse": saml_resp_b64, "RelayState": relay}, follow_redirects=False)
    assert r_s2.status_code == 302
    assert r_s2.headers["location"] == "/setup"
    tok_saml = c_saml.cookies.get(sessions.SESSION_COOKIE)
    s_saml = sessions.validate_session(tok_saml, touch=False)
    assert s_saml is not None
    assert s_saml["auth_method"] == "saml"
    row_saml = next(s for s in sessions.list_sessions(s_saml["user_id"], session_token=tok_saml) if s["id"] == s_saml["id"])
    assert row_saml["saml_name_id"] == "nid-saml-1"
    assert row_saml["saml_session_index"] == "sidx-1"
    assert s_saml["mfa_enroll_required"] is False
    assert _audit_events("auth.login")[-1]["data"]["method"] == "saml"


# ---------------------------------------------------------------------------
# 4. PKCE client-login, consent page ("desktop sync"), and /api/auth/exchange
# ---------------------------------------------------------------------------


def test_pkce_client_login_consent_desktop_sync_and_exchange(api_app):
    """Pin /auth/client-login, consent page ('desktop sync', enterprise_tab.py:2176), and /api/auth/exchange."""
    _toggles()
    u = users.create_user("sync_op", "operator", password=OP_PW)
    verifier, challenge = _pkce_pair("s" * 50)
    redir = "http://127.0.0.1:43210/cb"

    c_hub = _setup_client()
    # Unauthenticated /auth/client-login redirects to /auth/login preserving query params.
    r_unauth = c_hub.get(
        f"/auth/client-login?redirect_uri={redir}&code_challenge={challenge}&code_challenge_method=S256&state=st1&client_type=pc-sync",
        follow_redirects=False,
    )
    assert r_unauth.status_code == 302
    assert r_unauth.headers["location"].startswith("/auth/login?")

    # Sign in on Hub console.
    assert c_hub.post("/auth/login", headers=ORIGIN, json={"username": "sync_op", "password": OP_PW}).status_code == 200

    # Authenticated /auth/client-login redirects to /auth/client-login/consent with __Host-fk_consent cookie.
    r_cl = c_hub.get(
        f"/auth/client-login?redirect_uri={redir}&code_challenge={challenge}&code_challenge_method=S256&state=st1&client_type=pc-sync",
        follow_redirects=False,
    )
    assert r_cl.status_code == 302
    consent_url = r_cl.headers["location"]
    assert consent_url.startswith("/auth/client-login/consent?id=")
    consent_cookies = _set_cookie_headers(r_cl, newnames.CONSENT_COOKIE)
    assert len(consent_cookies) == 1
    assert "httponly" in consent_cookies[0].lower() and "secure" in consent_cookies[0].lower()

    # GET consent page pins "desktop sync" wording (enterprise_tab.py:2176), host/port, and username.
    r_page = c_hub.get(consent_url)
    assert r_page.status_code == 200
    assert "desktop sync" in r_page.text
    assert "127.0.0.1" in r_page.text and "43210" in r_page.text
    assert "sync_op" in r_page.text
    assert "action='/auth/client-login/consent'" in r_page.text

    rec_id = parse_qs(urlparse(consent_url).query)["id"][0]

    # POST consent mints single-use PKCE code and redirects to loopback callback with state echoed.
    r_allow = c_hub.post("/auth/client-login/consent", headers=ORIGIN, data={"id": rec_id}, follow_redirects=False)
    assert r_allow.status_code == 302
    cb_loc = r_allow.headers["location"]
    assert cb_loc.startswith(f"{redir}?")
    cb_qs = parse_qs(urlparse(cb_loc).query)
    assert cb_qs["state"] == ["st1"]
    raw_code = cb_qs["code"][0]

    # POST /api/auth/exchange trades code + verifier for a client token.
    c_api = _api_client(api_app)
    r_ex = c_api.post("/api/auth/exchange", json={"code": raw_code, "code_verifier": verifier, "redirect_uri": redir})
    assert r_ex.status_code == 200, r_ex.text
    ex_body = r_ex.json()
    assert ex_body["token"].startswith("fks_")
    assert ex_body["user"] == {"id": u["id"], "username": "sync_op"}
    assert ex_body["role"] == "operator"
    assert isinstance(ex_body["permissions"], list) and len(ex_body["permissions"]) > 0
    assert ex_body["must_change_password"] is False

    sess = sessions.validate_session(ex_body["token"], touch=False)
    assert sess is not None and SES_ID_RE.fullmatch(sess["id"]) and sess["kind"] == "client"
    _assert_pkce_auth_method(sess["auth_method"], "local")
    _assert_pkce_auth_method(_audit_events("auth.login")[-1]["data"]["method"], "local")

    # Reusing the code fails with 401 invalid_code + auth.login_failed(reason="invalid_code").
    r_ex_again = c_api.post("/api/auth/exchange", json={"code": raw_code, "code_verifier": verifier,
                                                         "redirect_uri": redir})
    assert r_ex_again.status_code == 401
    assert r_ex_again.json()["error"] == "invalid_code"
    assert _audit_events("auth.login_failed")[-1]["data"]["reason"] == "invalid_code"

    # Unknown client_type renders "an unknown client" (never echoing untrusted text); Android URI requires S256.
    r_unk_cl = c_hub.get(
        f"/auth/client-login?redirect_uri={redir}&code_challenge={challenge}&client_type=attacker-label",
        follow_redirects=False,
    )
    assert r_unk_cl.status_code == 302
    r_unk_page = c_hub.get(r_unk_cl.headers["location"])
    assert r_unk_page.status_code == 200
    assert "an unknown client" in r_unk_page.text
    assert "attacker-label" not in r_unk_page.text

    r_app_no_s256 = c_hub.get(
        f"/auth/client-login?redirect_uri=spoolwarden://auth/callback&code_challenge={challenge}",
        follow_redirects=False,
    )
    assert r_app_no_s256.status_code == 400
    r_app_ok = c_hub.get(
        f"/auth/client-login?redirect_uri=spoolwarden://auth/callback&code_challenge={challenge}&code_challenge_method=S256",
        follow_redirects=False,
    )
    assert r_app_ok.status_code == 302
    r_app_page = c_hub.get(r_app_ok.headers["location"])
    assert r_app_page.status_code == 200 and "app on your phone" in r_app_page.text


# ---------------------------------------------------------------------------
# 5. Bind-password error text pinning ("directory URL", enterprise_tab.py:976)
# ---------------------------------------------------------------------------


def test_ldap_retarget_bind_password_error_text_mentions_directory_url():
    """Pin enterprise_tab.py:976 error text requiring bind_password when changing the directory URL."""
    pol = _toggles(ldap_sso=True)
    pol["ldap"].update({"url": "ldaps://dir-one.example.test", "bind_dn": "cn=svc,dc=example,dc=test"})
    policy.save_policy(pol)
    users.set_secret("ldap_bind_pw", "existing-directory-secret")
    users.create_user("boss", "administrator", password=ADMIN_PW)

    c = _setup_client()
    assert c.post("/auth/login", headers=ORIGIN, json={"username": "boss", "password": ADMIN_PW}).status_code == 200

    r = c.post(
        "/setup/api/enterprise/ldap",
        headers=ORIGIN,
        json={"url": "ldaps://dir-two.example.test"},
    )
    assert r.status_code == 400, r.text
    body = r.json()
    assert "directory URL" in body["error"]
    assert body["error"] == "bind_password is required when changing the directory URL, TLS settings or bind DN"
    assert body["field"] == "bind_password"


# ---------------------------------------------------------------------------
# 6. Phone Web App (/intake) and Web Unit approval relay (web/app.py)
# ---------------------------------------------------------------------------


def test_intake_web_app_session_restrictions_and_rbac_denial():
    """Pin /intake/api/* unauthenticated 401, restriction 403s, and viewer RBAC denial emitting auth.denied."""
    _toggles()

    class _StubTools:
        def cfg(self):
            return config.load()

    app = Starlette(
        routes=intake.IntakeApp(
            _StubTools(),
            public_url=None,
            lan_cidrs=["127.0.0.0/8"],
            push=False,
            host_ok=lambda _r: True,
        ).routes()
    )
    ic = TestClient(app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")

    # Unauthenticated -> 401 session_expired.
    r_anon = ic.get("/intake/api/spools")
    assert r_anon.status_code == 401
    assert r_anon.json()["error"] == "session_expired"
    assert r_anon.json()["code"] == "session_expired"

    # must_change_password restriction -> 403 password_change_required.
    users.create_user("in_pw", "operator", password=OP_PW, must_change_password=True)
    ic.cookies.set(sessions.SESSION_COOKIE, _hub_session_cookie("in_pw", OP_PW))
    r_pw = ic.get("/intake/api/spools")
    assert r_pw.status_code == 403
    assert r_pw.json() == {"error": "password_change_required"}

    # mfa_enroll_required restriction -> 403 mfa_enroll_required.
    _toggles(mfa_enabled=True)
    users.create_user("in_mfa", "operator", password=OP_PW)
    ic.cookies.set(sessions.SESSION_COOKIE, _hub_session_cookie("in_mfa", OP_PW))
    r_mfa = ic.get("/intake/api/spools")
    assert r_mfa.status_code == 403
    assert r_mfa.json() == {"error": "mfa_enroll_required", "mfa_enroll_required": True}

    # Viewer RBAC denial on write -> 403 forbidden + auth.denied event.
    _toggles(mfa_enabled=False)
    users.create_user("in_view", "viewer", password=OP_PW)
    ic.cookies.set(sessions.SESSION_COOKIE, _hub_session_cookie("in_view", OP_PW))
    r_deny = ic.post("/intake/api/add", headers=ORIGIN, json={})
    assert r_deny.status_code == 403
    assert r_deny.json()["error"] == "forbidden"
    denied_evs = _audit_events("auth.denied")
    assert denied_evs and denied_evs[-1]["data"]["path"] == "/intake/api/add"


def test_web_unit_hub_admin_approval_relay(api_app, monkeypatch):
    """Pin web.app.hub_admin_approval R5 password+code relay against a live Kit API server."""
    _toggles()
    _wire_helper(monkeypatch, _real_helper_call)
    admin = users.create_user("relay_boss", "administrator", password=ADMIN_PW)
    op = users.create_user("relay_op", "operator", password=OP_PW)
    web_tok = pairing.issue("web-unit", role=pairing.WEB_ROLE).token
    pairing.check(web_tok)

    running = serving.start(api_app)
    try:
        class _KitProxy:
            base = running.url

            def _token(self) -> str:
                return web_tok

            def _ctx(self):
                return None

        # Non-admin refused with signin_admin_not_admin.
        assert web_app.hub_admin_approval(_KitProxy, "relay_op", OP_PW, "", client="127.0.0.1") == "signin_admin_not_admin"
        # Wrong password refused with signin_admin_wrong.
        assert web_app.hub_admin_approval(_KitProxy, "relay_boss", "bad-pw-000", "", client="127.0.0.1") == "signin_admin_wrong"
        # Admin without MFA succeeds and cleans up its temporary session.
        res = web_app.hub_admin_approval(_KitProxy, "relay_boss", ADMIN_PW, "", client="127.0.0.1")
        assert isinstance(res, dict) and res["id"] == admin["id"] and res.get("approval"), res
        assert sessions.list_sessions(admin["id"]) == []

        # Admin with MFA: missing code -> signin_admin_code_needed; valid TOTP -> {"id": admin["id"]}.
        secret, _ = _enrol_totp(api_app, "relay_boss", ADMIN_PW)
        assert web_app.hub_admin_approval(_KitProxy, "relay_boss", ADMIN_PW, "", client="127.0.0.1") == "signin_admin_code_needed"
        res = web_app.hub_admin_approval(_KitProxy, "relay_boss", ADMIN_PW, _next_totp(secret), client="127.0.0.1")
        assert isinstance(res, dict) and res["id"] == admin["id"] and res.get("approval"), res
        assert sessions.list_sessions(admin["id"]) == []
        assert sessions.list_sessions(op["id"]) == []
    finally:
        running.stop()
