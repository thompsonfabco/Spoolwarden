"""Enterprise login, cycle 2 (group c): credentials issued under a weaker state never survive the move to a stronger one
(pattern P7: F-064, F-069), administrator failure counters keyed on the address first, the network second and the
account last (pattern P9: F-067, F-068, F-106), session-bound secret checks reserved before they are verified (F-105),
and the admin allow-list decided before the second factor on MFA verify (F-116).

Each test names in its docstring what it saw on 8a420c13c."""
from __future__ import annotations

import ast
import asyncio
import inspect
import threading
import time
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import api, config, event_sink, pairing, setup_helper, setup_page
from filament_kit.enterprise import mfa, policy, secrets_store, service_accounts, sessions, users
from filament_kit.spoolman import Spoolman

ORIGIN = {"Origin": "https://workshop-hub:8710"}
PKG = Path(api.__file__).resolve().parent
OP_PW, ADMIN_PW = "Lm2-violet-anchor-77", "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    sessions.clear_rate_limits()
    yield
    sessions.clear_rate_limits()


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return pol


class _Helper:
    """The setup page's helper running the real root-helper handler for password checks; every other op is ok."""

    def __call__(self, req):
        if req.get("op") == "enterprise_auth_local":
            try:
                return {"ok": True, **setup_helper._enterprise_auth_local(req)}
            except setup_helper.Refused as e:
                return {"ok": False, "status": e.status, "error": e.message}
        return {"ok": True}


def _setup_client(ip: str = "127.0.0.1") -> TestClient:
    page = setup_page.SetupPage(helper=_Helper(), hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(ip, 1234), base_url="https://workshop-hub:8710")


@pytest.fixture
def api_app(spoolman_url):
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _api_client(app, ip: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(ip, 1234), base_url="https://workshop-hub:8710")


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _enrol(uid: str) -> str:
    secret = mfa.generate_totp_secret()
    _, rec_hashes = mfa.generate_recovery_codes()
    users.set_user_mfa(uid, True, secrets_store.encrypt_secret(f"mfa:{uid}", secret), rec_hashes, last_step=0)
    return secret


def _wrong_code(secret: str) -> str:
    good = {mfa.totp_code(secret, time.time() + d * 30) for d in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in good)


def _kw(fn, **maybe) -> dict:
    """The keyword arguments `fn` accepts (8a420c13c has fewer: the test then runs on what is there)."""
    params = inspect.signature(fn).parameters
    return {k: v for k, v in maybe.items() if k in params}


def _session(user: dict, *, kind: str = "browser", satisfied: bool = False, **kw) -> str:
    return sessions.create_session(user, kind=kind, auth_method="local",
                                   **_kw(sessions.create_session, mfa_satisfied=satisfied), **kw)[0]


def _lockouts() -> dict:
    return users._parse_lockouts_xml(users._read_nofollow(users._lockouts_path()))


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, _s: float) -> None:
        return None


# ---------------------------------------------------------------------------
# F-064 (P7): a password-only token taken before enrolment never becomes a full token
# ---------------------------------------------------------------------------


def test_f064_reviewer_b_proof_password_token_before_enrolment_is_refused_after_it(api_app):
    """Before (B's proof): T1 PATCH /api/spools/1 -> 403 mfa_enroll_required; after the account enrolled elsewhere
    (set_user_mfa + clear_mfa_enroll_required, as the confirm handler did) -> 404 from Spoolman: authorization
    passed."""
    u = users.create_user("op_u", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    c = _api_client(api_app)
    body = c.post("/api/auth/login", json={"username": "op_u", "password": OP_PW, "client": "pc-sync"}).json()
    t1 = body["token"]
    r = c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 500})
    assert r.status_code == 403 and r.json()["error"] == "mfa_enroll_required", r.text
    _enrol(u["id"])
    sessions.clear_mfa_enroll_required(u["id"])
    r = c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 500})
    assert r.status_code in (401, 403), r.text


def test_f064_kit_api_enrolment_revokes_other_sessions_and_keeps_the_enrolling_one(api_app):
    """Before: the real user's enrolment through /api/auth/mfa/confirm cleared the flag on the attacker's T1 too."""
    u = users.create_user("op_v", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    c = _api_client(api_app)
    t1 = c.post("/api/auth/login", json={"username": "op_v", "password": OP_PW}).json()["token"]
    t2 = c.post("/api/auth/login", json={"username": "op_v", "password": OP_PW}).json()["token"]
    code, _exp = mfa.issue_enrol_code(u["id"])
    en = c.post("/api/auth/mfa/enroll", headers=_h(t2), json={"enrol_code": code})
    assert en.status_code == 200, en.text
    cf = c.post("/api/auth/mfa/confirm", headers=_h(t2), json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text
    assert c.get("/api/auth/me", headers=_h(t1)).status_code == 401
    assert c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 1}).status_code == 401
    assert c.get("/api/auth/me", headers=_h(t2)).status_code == 200          # the enrolling session goes on
    me = sessions.validate_session(t2, touch=False)
    assert me is not None and not me["mfa_enroll_required"]


def test_f064_console_enrolment_ends_a_password_only_browser_session():
    """Before: the console's confirm cleared mfa_enroll_required on every session of the account."""
    u = users.create_user("op_w", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    attacker = _setup_client()
    r = attacker.post("/auth/login", headers=ORIGIN, json={"username": "op_w", "password": OP_PW})
    assert r.status_code == 200 and r.json()["mfa_enroll_required"] is True
    owner = _setup_client()
    assert owner.post("/auth/login", headers=ORIGIN, json={"username": "op_w", "password": OP_PW}).status_code == 200
    code, _ = mfa.issue_enrol_code(u["id"])
    en = owner.post("/setup/api/auth/mfa/enroll", headers=ORIGIN, json={"enrol_code": code})
    assert en.status_code == 200, en.text
    cf = owner.post("/setup/api/auth/mfa/confirm", headers=ORIGIN, json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text
    assert attacker.get("/auth/me").json()["authenticated"] is False
    assert owner.get("/auth/me").json()["authenticated"] is True


def test_f064_enrolment_by_any_path_refuses_sessions_that_never_passed_the_factor():
    """Before: a password-only session of an account enrolled by a path that revokes nothing (an administrator's
    set_user_mfa, the root helper) was a full session. The per-session record covers every path."""
    u = users.create_user("op_x", "operator", password=OP_PW)
    _toggles()
    plain = _session(u, kind="client")                       # MFA not required yet: a full session
    assert sessions.validate_session(plain)["mfa_enroll_required"] is False
    _enrol(u["id"])
    assert sessions.validate_session(plain) is None
    proven = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    assert sessions.validate_session(proven) is not None     # a session that passed the factor is kept


def test_f064_pkce_code_from_a_password_only_sign_in_is_refused_once_the_account_enrols():
    """Before: a code minted before enrolment was exchanged for a full client token after it."""
    u = users.create_user("op_y", "operator", password=OP_PW)
    _toggles()
    import base64
    import hashlib
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    code = sessions.create_pkce_code(u, "pc-sync", challenge, "http://127.0.0.1:5000/cb",
                                     **_kw(sessions.create_pkce_code, mfa_satisfied=False))
    _enrol(u["id"])
    try:
        tok, _ = sessions.exchange_pkce_code(code, verifier, "pc-sync", "http://127.0.0.1:5000/cb")
    except sessions.SessionError:
        tok = None
    assert tok is None or sessions.validate_session(tok) is None
    good = sessions.create_pkce_code(users.get_user(u["id"]), "pc-sync", challenge, "http://127.0.0.1:5000/cb",
                                     **_kw(sessions.create_pkce_code, mfa_satisfied=True))
    tok, _ = sessions.exchange_pkce_code(good, verifier, "pc-sync", "http://127.0.0.1:5000/cb")
    assert sessions.validate_session(tok) is not None


def test_f064_mfa_verified_sign_ins_are_full_sessions(api_app):
    """The second factor marks the session on the kit API and the console (and nothing else does)."""
    u = users.create_user("op_z", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    c = _api_client(api_app)
    tok = c.post("/api/auth/login", json={"username": "op_z", "password": OP_PW}).json()["mfa_token"]
    r = c.post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": mfa.totp_code(secret)})
    assert r.status_code == 200, r.text
    assert c.get("/api/auth/me", headers=_h(r.json()["token"])).status_code == 200
    s = _setup_client()
    tok = s.post("/auth/login", headers=ORIGIN, json={"username": "op_z", "password": OP_PW}).json()["mfa_token"]
    # the same TOTP step is refused twice (replay): move the stored step back
    users.set_user_mfa(u["id"], True, secrets_store.encrypt_secret(f"mfa:{u['id']}", secret), [], last_step=0)
    r = s.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": tok, "code": mfa.totp_code(secret)})
    assert r.status_code == 200, r.text
    assert s.get("/auth/me").json()["authenticated"] is True


# ---------------------------------------------------------------------------
# P7 class: every credential type against every state change
# ---------------------------------------------------------------------------

CREDENTIALS = ("browser_session", "client_session", "pkce_code", "mfa_challenge", "mcp_code", "mcp_access",
               "mcp_refresh", "device_token", "service_account_key", "enrol_code")
CHANGES = ("first_enrolment", "mfa_reset", "role_change", "multiuser_login_on", "rbac_on", "mfa_toggle_on",
           "legacy_device_off", "account_disabled")


def _scenario_session(kind: str, change: str) -> str:
    """'refused' or 'downgraded': a session minted before `change` is re-checked after it."""
    u = users.create_user(f"m_{kind[:1]}_{change[:6]}", "operator", password=OP_PW)
    if change == "mfa_reset":
        _enrol(u["id"])
        _toggles(mfa_enabled=True)
        tok = _session(users.get_user(u["id"]), kind=kind, satisfied=True)
        users.set_user_mfa(u["id"], False, "", [], 0)
        mfa.reset_user_mfa_state(u["id"])
        return "downgraded" if sessions.validate_session(tok)["mfa_enroll_required"] else "kept"
    users.create_user(f"keep_{kind[:1]}_{change[:6]}", "administrator", password=ADMIN_PW)
    _toggles()
    tok = _session(u, kind=kind)
    if change == "account_disabled":
        users.update_user(u["id"], active=False)
        return "refused" if sessions.validate_session(tok) is None else "kept"
    if change == "first_enrolment":
        _enrol(u["id"])
        return "refused" if sessions.validate_session(tok) is None else "kept"
    if change == "role_change":
        _toggles(mfa_require_admins=True)
        users.update_user(u["id"], role="administrator")
        got = sessions.validate_session(tok)          # a role change revokes the account's sessions
        if got is None:
            return "refused"
        return "downgraded" if got["role"] == "administrator" and got["mfa_enroll_required"] else "kept"
    if change == "mfa_toggle_on":
        _toggles(mfa_enabled=True)
        return "downgraded" if sessions.validate_session(tok)["mfa_enroll_required"] else "kept"
    raise AssertionError(change)


def _scenario_pkce(change: str) -> str:
    import base64
    import hashlib
    u = users.create_user(f"p_{change[:8]}", "operator", password=OP_PW)
    _toggles()
    verifier = "w" * 50
    ch = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    code = sessions.create_pkce_code(u, "pc-sync", ch, "http://127.0.0.1:5000/cb")
    if change == "first_enrolment":
        _enrol(u["id"])
    elif change == "role_change":
        _toggles(mfa_require_admins=True)
        users.update_user(u["id"], role="administrator")
    elif change == "mfa_toggle_on":
        _toggles(mfa_enabled=True)
    elif change == "account_disabled":
        users.update_user(u["id"], active=False)
    try:
        tok, _ = sessions.exchange_pkce_code(code, verifier, "pc-sync", "http://127.0.0.1:5000/cb")
    except sessions.SessionError:
        return "refused"
    got = sessions.validate_session(tok)
    if got is None:
        return "refused"
    return "downgraded" if got["mfa_enroll_required"] else "kept"


def _scenario_mfa_challenge(change: str) -> str:
    u = users.create_user("c_reset", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    tok = sessions.create_mfa_challenge(users.get_user(u["id"]), "local")
    users.set_user_mfa(u["id"], False, "", [], 0)
    mfa.reset_user_mfa_state(u["id"])
    return "refused" if not mfa.verify_user_mfa(u["id"], mfa.totp_code(secret)) else "kept"


def _mcp_grant(tmp: Path, flag: dict, approved_by: str = ""):
    from mcp.shared.auth import OAuthClientInformationFull

    from filament_kit.web import auth
    store = auth.Store(tmp / "web" / "oauth.json")
    cb = "https://claude.ai/api/mcp/auth_callback"
    store.d["clients"]["cid"] = OAuthClientInformationFull(client_id="cid", redirect_uris=[cb]).model_dump(mode="json")
    prov = auth.Provider(store, "https://mcp.example.test/filament",
                         **_kw(auth.Provider, admin_required=lambda: flag["on"]))
    code = "code-" + approved_by
    store.d["codes"][auth._h(code)] = {"scopes": ["filament"], "expires_at": time.time() + 300, "client_id": "cid",
                                       "code_challenge": "x", "redirect_uri": cb,
                                       "redirect_uri_provided_explicitly": True, "resource": None,
                                       **({"approved_by": approved_by} if approved_by else {})}
    client = asyncio.run(prov.get_client("cid"))
    return prov, client, code


def _scenario_mcp(kind: str, tmp: Path) -> str:
    """A connector approved with the passphrase alone, then multi-user login turned on."""
    from mcp.server.auth.provider import TokenError
    flag = {"on": False}
    prov, client, code = _mcp_grant(tmp, flag)

    async def run() -> str:
        if kind == "mcp_code":
            flag["on"] = True
            ac = await prov.load_authorization_code(client, code)
            if ac is None:
                return "refused"
            try:
                await prov.exchange_authorization_code(client, ac)
            except TokenError:
                return "refused"
            return "kept"
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        flag["on"] = True
        if kind == "mcp_access":
            return "refused" if await prov.load_access_token(tokens.access_token) is None else "kept"
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        return "refused" if rt is None else "kept"

    return asyncio.run(run())


def _scenario_device(change: str, app) -> str:
    users.create_user("boss_d", "administrator", password=ADMIN_PW)
    dev = pairing.redeem_code(pairing.issue("Shop phone").code)
    c = TestClient(app, raise_server_exceptions=False)
    if change == "multiuser_login_on":
        _toggles(multiuser_login=True, allow_legacy_device_tokens=False)
    elif change == "legacy_device_off":
        _toggles(allow_legacy_device_tokens=True)
        assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1}).status_code == 404
        _toggles(allow_legacy_device_tokens=False)
    elif change == "rbac_on":
        _toggles(allow_legacy_device_tokens=True)
        pol = policy.load_policy()
        pol["devices"]["legacy_role"] = "viewer"
        policy.save_policy(pol)
        r = c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1})
        return "downgraded" if r.status_code == 403 else "kept"
    r = c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1})
    return "refused" if r.status_code in (401, 403) else "kept"


def _scenario_service_account(change: str) -> str:
    """The owner of a service account leaves: the key minted under the owner's account is refused."""
    owner = users.create_user("sa_owner", "administrator", password=ADMIN_PW)
    users.create_user("sa_other", "administrator", password=ADMIN_PW)
    _toggles()
    raw, _acc = service_accounts.create_service_account("ci-bot", "operator", owner_id=owner["id"])
    assert service_accounts.verify_token(raw) is not None
    users.update_user(owner["id"], active=False)
    return "refused" if service_accounts.verify_token(raw) is None else "kept"


def _scenario_enrol_code(app) -> str:
    u = users.create_user("e_code", "operator", password=OP_PW)
    _toggles()
    code, _ = mfa.issue_enrol_code(u["id"])
    _enrol(u["id"])
    tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    r = _api_client(app).post("/api/auth/mfa/enroll", headers=_h(tok), json={"enrol_code": code})
    return "refused" if r.status_code == 403 else "kept"


# (credential, change) -> expected outcome, or "n/a: <why that change is not a stronger state for it>"
MATRIX: dict[tuple[str, str], str] = {}
for _cred in ("browser_session", "client_session"):
    MATRIX.update({
        (_cred, "first_enrolment"): "refused",
        (_cred, "mfa_reset"): "downgraded",
        (_cred, "role_change"): "refused",
        (_cred, "mfa_toggle_on"): "downgraded",
        (_cred, "multiuser_login_on"): "n/a: user sessions are role-checked whatever the toggles (I1)",
        (_cred, "rbac_on"): "n/a: user sessions are role-checked whatever the toggles (I1)",
        (_cred, "legacy_device_off"): "n/a: not a device token",
        (_cred, "account_disabled"): "refused",
    })
MATRIX.update({
    ("pkce_code", "first_enrolment"): "refused",
    ("pkce_code", "role_change"): "refused",
    ("pkce_code", "mfa_toggle_on"): "downgraded",
    ("pkce_code", "mfa_reset"): "n/a: a weaker state (the session it gives is re-checked like any other)",
    ("pkce_code", "multiuser_login_on"): "n/a: gives a user session, role-checked whatever the toggles (I1)",
    ("pkce_code", "rbac_on"): "n/a: gives a user session, role-checked whatever the toggles (I1)",
    ("pkce_code", "legacy_device_off"): "n/a: not a device token",
    ("pkce_code", "account_disabled"): "refused",
    ("mfa_challenge", "account_disabled"): "n/a: 180 s; verify refuses a disabled account (account_disabled)",
    ("mfa_challenge", "mfa_reset"): "refused",
    ("mfa_challenge", "first_enrolment"): "n/a: only an enrolled account gets a challenge",
    ("mfa_challenge", "role_change"): "n/a: 180 s; the session it gives reads the role live",
    ("mfa_challenge", "mfa_toggle_on"): "n/a: only an enrolled account gets a challenge",
    ("mfa_challenge", "multiuser_login_on"): "n/a: gives a user session (I1)",
    ("mfa_challenge", "rbac_on"): "n/a: gives a user session (I1)",
    ("mfa_challenge", "legacy_device_off"): "n/a: not a device token",
    ("device_token", "multiuser_login_on"): "refused",
    ("device_token", "legacy_device_off"): "refused",
    ("device_token", "rbac_on"): "downgraded",
    ("service_account_key", "account_disabled"): "refused",
    ("service_account_key", "role_change"): "n/a: its role is its own, read on every use",
    ("service_account_key", "first_enrolment"): "n/a: a service account has no second factor",
    ("service_account_key", "mfa_reset"): "n/a: a service account has no second factor",
    ("service_account_key", "mfa_toggle_on"): "n/a: a service account has no second factor",
    ("service_account_key", "multiuser_login_on"): "n/a: always its own role, checked on every use",
    ("service_account_key", "rbac_on"): "n/a: always its own role, checked on every use",
    ("service_account_key", "legacy_device_off"): "n/a: not a device token",
    ("enrol_code", "first_enrolment"): "refused",
    ("enrol_code", "mfa_reset"): "n/a: a reset is what a code is issued for (single use, 15 minutes)",
    ("enrol_code", "role_change"): "n/a: bound to the account, not to a role",
    ("enrol_code", "mfa_toggle_on"): "n/a: a stronger rule needs enrolment, which the code serves",
    ("enrol_code", "multiuser_login_on"): "n/a: used from a user session only",
    ("enrol_code", "rbac_on"): "n/a: used from a user session only",
    ("enrol_code", "legacy_device_off"): "n/a: not a device token",
    ("enrol_code", "account_disabled"): "n/a: used from a user session only, which is refused",
})
for _cred in ("mcp_code", "mcp_access", "mcp_refresh"):
    MATRIX.update({
        (_cred, "multiuser_login_on"): "refused",
        (_cred, "first_enrolment"): "n/a: no user behind a connector grant (the approval is the administrator's)",
        (_cred, "mfa_reset"): "n/a: no user behind a connector grant",
        (_cred, "role_change"): "n/a: the web unit's role is decided on every call (I3)",
        (_cred, "rbac_on"): "n/a: the web unit's role is decided on every call (I3)",
        (_cred, "mfa_toggle_on"): "n/a: no user behind a connector grant",
        (_cred, "legacy_device_off"): "n/a: the web unit is not a legacy device",
        (_cred, "account_disabled"): "n/a: no user behind a connector grant",
    })
for _cred in ("device_token",):
    MATRIX.update({
        (_cred, "first_enrolment"): "n/a: no user behind a device token",
        (_cred, "mfa_reset"): "n/a: no user behind a device token",
        (_cred, "role_change"): "n/a: the device role is read from the policy on every call",
        (_cred, "mfa_toggle_on"): "n/a: no user behind a device token",
        (_cred, "account_disabled"): "n/a: no user behind a device token (unpairing ends it)",
    })


def test_p7_matrix_is_complete_for_every_credential_kind_in_the_code():
    """Every credential the code mints (session store elements, OAuth store kinds, device pairings, service
    accounts, enrolment codes) is in the matrix, and every (credential, change) pair is decided."""
    rendered = sessions._render_sessions_xml(
        [{"id": "s", "token_hash": "h", "user_id": "u", "username": "n", "role": "viewer", "kind": "client",
          "auth_method": "local", "client_ip": "", "user_agent": "", "created_at": 0.0, "last_seen_at": 0.0,
          "expires_at": 0.0, "idle_expires_at": 0.0, "idle_s": 0, "sliding_s": 0}],
        [{"code_hash": "h", "user_id": "u", "username": "n", "role": "viewer", "client_type": "", "code_challenge": "",
          "redirect_uri": "", "expires_at": 0.0}],
        [{"token_hash": "h", "user_id": "u", "username": "n", "role": "viewer", "auth_method": "local",
          "expires_at": 0.0}],
    )
    import xml.etree.ElementTree as ET
    tags = {el.tag for el in ET.fromstring(rendered)}
    store_kinds = {"session": {"browser_session", "client_session"}, "pkce": {"pkce_code"},
                   "mfa_challenge": {"mfa_challenge"}}
    assert tags == set(store_kinds), f"a new credential kind in sessions.xml: {tags - set(store_kinds)}"
    from filament_kit.web import auth
    oauth = {"codes": "mcp_code", "access": "mcp_access", "refresh": "mcp_refresh"}
    assert set(auth._EXPIRING) - {"used"} == set(oauth), "a new OAuth credential kind"
    found = set().union(*store_kinds.values()) | set(oauth.values()) | {"device_token", "service_account_key",
                                                                         "enrol_code"}
    assert found == set(CREDENTIALS)
    missing = [(c, ch) for c in CREDENTIALS for ch in CHANGES if (c, ch) not in MATRIX]
    assert not missing, missing


_RUN = sorted(k for k, v in MATRIX.items() if not v.startswith("n/a"))


@pytest.mark.parametrize("cred,change", _RUN, ids=[f"{c}-{ch}" for c, ch in _RUN])
def test_p7_credential_minted_before_a_change_is_refused_or_downgraded_after_it(cred, change, api_app, tmp_path):
    """Before: a password-only session and a PKCE code survived the first enrolment; connector grants survived
    multi-user login being turned on."""
    if cred in ("browser_session", "client_session"):
        got = _scenario_session(cred.split("_")[0], change)
    elif cred == "pkce_code":
        got = _scenario_pkce(change)
    elif cred == "mfa_challenge":
        got = _scenario_mfa_challenge(change)
    elif cred.startswith("mcp_"):
        pytest.importorskip("mcp")
        got = _scenario_mcp(cred, tmp_path)
    elif cred == "device_token":
        got = _scenario_device(change, api_app)
    elif cred == "service_account_key":
        got = _scenario_service_account(change)
    elif cred == "enrol_code":
        got = _scenario_enrol_code(api_app)
    else:
        raise AssertionError(cred)
    assert got == MATRIX[(cred, change)], (cred, change, got)


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == name) or (isinstance(f, ast.Name) and f.id == name):
                out.append(node)
    return out


def test_p7_every_session_and_pkce_code_records_whether_the_second_factor_was_passed():
    """Class check (AST): every create_session, create_pkce_code and consent-reply call in the package states
    `mfa_satisfied`, so no new sign-in path can mint a credential without saying which state it was issued under."""
    unstated = []
    for path in PKG.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name in ("create_session", "create_pkce_code", "_pkce_consent_reply"):
            for call in _calls(tree, name):
                # the consent POST forwards the consent reply's own keywords (`**rec["pkce_kw"]`), stated there
                forwarded = any(k.arg is None and "pkce_kw" in ast.unparse(k.value) for k in call.keywords)
                if not forwarded and not any(k.arg == "mfa_satisfied" for k in call.keywords):
                    unstated.append(f"{path.relative_to(PKG)}:{call.lineno} {name}")
    assert not unstated, unstated


# ---------------------------------------------------------------------------
# F-069 (P7): connector grants approved before multi-user login
# ---------------------------------------------------------------------------


def test_f069_grant_approved_before_multi_user_login_is_refused_after_it(tmp_path):
    """Before (B): approve with the module off, turn multi-user login on, refresh, call a tool: the refresh gave new
    tokens and the access token loaded."""
    pytest.importorskip("mcp")
    from mcp.server.auth.provider import TokenError
    flag = {"on": False}
    prov, client, code = _mcp_grant(tmp_path, flag)

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        flag["on"] = True
        assert await prov.load_access_token(tokens.access_token) is None
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        if rt is not None:
            with pytest.raises(TokenError):
                await prov.exchange_refresh_token(client, rt, [])
        flag["on"] = False                                     # module off again: as before
        assert await prov.load_access_token(tokens.access_token) is not None

    asyncio.run(run())


def test_f069_grant_an_administrator_approved_survives_the_toggle_and_its_refreshes(tmp_path):
    pytest.importorskip("mcp")
    flag = {"on": True}
    prov, client, code = _mcp_grant(tmp_path, flag, approved_by="boss")

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        assert await prov.load_access_token(tokens.access_token) is not None
        for _ in range(2):
            flag["on"] = not flag["on"]
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        again = await prov.exchange_refresh_token(client, rt, [])
        assert await prov.load_access_token(again.access_token) is not None

    asyncio.run(run())


def test_f069_login_page_records_the_approving_administrator_and_the_app_wires_the_check(tmp_path):
    pytest.importorskip("mcp")
    from urllib.parse import parse_qs, urlparse

    from filament_kit.web import auth
    public, origin, home = "https://mcp.example.test/filament", "https://mcp.example.test", ("192.168.1.20", 50000)
    passfile = tmp_path / "web_passphrase"
    passfile.write_text(auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    store = auth.Store(tmp_path / "web" / "oauth.json")
    routes = auth.login_routes(store, public, passfile, lan_cidrs=["192.168.1.0/24"], lockout=auth.Lockout(),
                               admin_required=lambda: True, admin_check=lambda u, p, c, ip: None)
    rid = "r1"
    store.pending[rid] = {"t": time.time(), "client_id": "cid", "client_name": "Connector",
                          "params": {"code_challenge": "x", "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                     "redirect_uri_provided_explicitly": True, "state": "s", "scopes": ["filament"]}}
    r = TestClient(Starlette(routes=routes), client=home).post(
        "/login", data={"req": rid, "passphrase": "correct horse battery", "admin_username": "boss",
                        "admin_password": ADMIN_PW, "admin_code": "123456"}, headers={"Origin": origin},
        follow_redirects=False)
    assert r.status_code == 302
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    assert store.d["codes"][auth._h(code)].get("approved_by") == "boss"
    src = (PKG / "web" / "app.py").read_text(encoding="utf-8")
    assert "auth.Provider(store, public, admin_required=enterprise_login_required)" in src


# ---------------------------------------------------------------------------
# F-067, F-068, F-106 (P9): address first, network second, account-wide ceiling
# ---------------------------------------------------------------------------


def _reserve(uid: str, pol: dict, client: str) -> float | None:
    try:
        return users.reserve_attempt(uid, admin=True, policy=pol, client=client, sleep=False)
    except users.AuthError:
        return None


def test_f067_a_day_of_wrong_codes_from_17_networks_is_accepted_fewer_than_720_times(monkeypatch):
    """Before (B): 16 per-network counters plus one overflow, each about 290 a day, the account-wide part only a 3 s
    slow-down: 2,880 of 2,880 tries (one every 30 s, round robin over 17 networks) were accepted."""
    admin = users.create_user("chief_a", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    nets = [f"2001:db8:{n:x}::7" for n in range(17)]
    start, accepted = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        if _reserve(admin["id"], pol, nets[(step // 30) % 17]) is not None:
            accepted += 1
    assert accepted < 720, accepted


def test_f067_wrong_passwords_share_the_same_ceiling(monkeypatch):
    """Before (A): the same budget held for passwords: about 5,000 a day from 17 networks."""
    admin = users.create_user("chief_b", "administrator", password=ADMIN_PW)
    _toggles()
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    start, accepted = clock.now, 0
    for step in range(0, 6 * 3600, 30):
        clock.now = start + step
        try:
            users.authenticate_local("chief_b", "wrong-password-1", client=f"198.51.{(step // 30) % 17}.7", tarpit=False)
        except users.AuthError as e:
            accepted += e.reason == "bad_password"
    assert accepted <= 2 * getattr(users, "ADMIN_ACCOUNT_MAX_FAILS", 64) + 1, accepted


@pytest.mark.parametrize("admin_ip,attacker_ips", [
    ("192.0.2.10", ["192.0.2.9"]),                                         # A: both in 192.0.2.0/24
    ("203.0.113.10", ["203.0.113.9"]),                                     # B: test_q2's shape
    ("2001:db8:1:2::10", [f"2001:db8:1:2::{i:x}" for i in range(100, 160)]),   # a host rotating in the /64
])
def test_f068_a_host_on_the_admins_own_network_cannot_keep_the_admin_out(monkeypatch, admin_ip, attacker_ips):
    """Before: the admin's /24 or /64 had one counter; one wrong try every 30 s from any host in it refused the
    admin's every try (0 of 144)."""
    admin = users.create_user("chief_c", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    users.remember_network(admin["id"], admin_ip)          # the admin signed in from here before
    start, attacker_tries, admin_in = clock.now, 0, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        if _reserve(admin["id"], pol, attacker_ips[(step // 30) % len(attacker_ips)]) is not None:
            attacker_tries += 1
        if step % 600 == 0:
            stamp = _reserve(admin["id"], pol, admin_ip)
            if stamp is not None:
                users.refund_attempt(admin["id"], stamp, clear=True, client=admin_ip)
                admin_in += 1
    assert admin_in == 144, admin_in
    assert attacker_tries < 720, attacker_tries


def test_f068_precheck_decides_as_the_reservation_does(monkeypatch):
    """The read-only precheck (answered before the try queues) refuses exactly when the reservation would."""
    admin = users.create_user("chief_d", "administrator", password=ADMIN_PW)
    pol = _toggles()
    users.remember_network(admin["id"], "192.0.2.10")
    for _ in range(6):
        _reserve(admin["id"], pol, "192.0.2.9")
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.9", policy=pol)[0] is True
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.10", policy=pol)[0] is False
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.11", policy=pol)[0] is False
    with pytest.raises(users.AuthError):
        users.check_lockout("chief_d", "192.0.2.9")
    users.check_lockout("chief_d", "192.0.2.10")


def test_f067_ceiling_spares_a_network_that_signed_in_and_raises_an_event(monkeypatch):
    """The account-wide ceiling holds back networks that never signed in; a network that did is never held by it.
    Reaching it is an audit event (for alerting)."""
    admin = users.create_user("chief_e", "administrator", password=ADMIN_PW)
    pol = _toggles()
    seen: list = []
    monkeypatch.setattr(event_sink, "emit", lambda kind, *a, **k: seen.append((kind, a)))
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    users.remember_network(admin["id"], "198.51.100.7")
    for n in range(users._MAX_NET_KEYS_PER_ACCOUNT):               # 16 networks, 5 tries each: 80 > the ceiling
        for _ in range(5):
            clock.now += 1
            _reserve(admin["id"], pol, f"2001:db8:a:{n:x}::7")
    assert users.login_precheck(user_id=admin["id"], client="2001:db8:a:0::8", policy=pol)[0] is True
    clock.now += 1
    assert _reserve(admin["id"], pol, "2001:db8:b:1::7") is None            # a new network waits
    assert _reserve(admin["id"], pol, "198.51.100.8") is not None           # the known network does not
    hits = [a for kind, a in seen if kind == "auth.login_failed" and a[1].get("reason") == "account_ceiling"]
    assert len(hits) == 1, seen


def test_f106_networks_inside_web_lan_share_an_overflow_counter():
    """Before: every /24 inside web.lan (10.0.0.0/8 by default) kept its own counter and never shared an overflow:
    20 /24s gave 20 counters. Now past the 16 slots they share one (web.lan's own, so guessers outside it cannot
    push the home networks onto a delayed counter); the explicit allow-list keeps its own counters."""
    admin = users.create_user("chief_f", "administrator", password=ADMIN_PW)
    pol = _toggles()
    assert "10.0.0.0/8" in (config.load().get("web") or {}).get("lan", [])
    for n in range(20):
        _reserve(admin["id"], pol, f"10.{n}.0.7")
    shared_keys = (users._overflow_key(admin["id"]), admin["id"] + "|net:lan*")
    own = [k for k in _lockouts() if k.startswith(admin["id"] + "|net:") and "|net:a:" not in k
           and k not in shared_keys]
    assert len(own) == users._MAX_NET_KEYS_PER_ACCOUNT, len(own)
    shared = sum(len(_lockouts().get(k, [])) for k in shared_keys)
    assert shared == 20 - users._MAX_NET_KEYS_PER_ACCOUNT
    pol["network"]["admin_allowlist"] = ["10.200.0.0/16"]
    policy.save_policy(pol)
    pol = policy.load_policy()
    for n in range(4):
        _reserve(admin["id"], pol, f"10.200.{n}.7")                        # the explicit allow-list keeps its own
    assert sum(len(_lockouts().get(k, [])) for k in shared_keys) == shared


def test_f106_outside_guessers_never_push_a_home_network_onto_their_delayed_overflow(api_app):
    """test_v1 (g5) for web.lan with the shared overflow rule: 16 outside /64s and 10 more on the outside overflow
    still let an administrator in from a new network inside web.lan."""
    admin = users.create_user("chief_g", "administrator", password=ADMIN_PW)
    pol = _toggles()
    for n in range(users._MAX_NET_KEYS_PER_ACCOUNT + 10):
        _reserve(admin["id"], pol, f"2001:db8:5:{n:x}::7")
    r = _api_client(api_app, "10.60.0.5").post("/api/auth/login", json={"username": "chief_g", "password": ADMIN_PW})
    assert r.status_code == 200, r.text


def test_p9_worst_case_store_with_known_addresses_stays_under_the_read_cap():
    """The bound of test_w1 (g5) with the known-address markers and address counters added."""
    now = 1_800_000_000.123456
    stamps = lambda n: [now - i - 0.123456 for i in range(n)]
    worst: dict[str, list[float]] = {}
    for a in range(50):
        uid = f"usr_{a:016x}"
        worst[uid] = stamps(users._MAX_FAILS_ACCOUNT_KEY)
        worst[users._overflow_key(uid)] = stamps(max(users._MAX_FAILS_PER_KEY, users._net_fails_cap(5)))
        worst[users._lan_overflow_key(uid)] = stamps(max(users._MAX_FAILS_PER_KEY, users._net_fails_cap(5)))
        for n in range(users.MAX_KNOWN_NETWORKS_PER_USER):
            worst[users._known_key(uid, f"10.{a}.{n}.1")] = [now]
        for n in range(users.MAX_KNOWN_ADDRESSES_PER_USER):
            worst[users._known_addr_key(uid, f"10.{a}.0.{n + 1}")] = [now]
    for i in range(users._MAX_PREAUTH_KEYS):
        worst[users.lockout_key_for_name(f"locked{i}")] = stamps(users._MAX_FAILS_PER_KEY)
    protected = len(users._render_lockouts_xml(worst))
    assert users._lockouts_size(worst) >= protected
    assert protected + users._LOCKOUTS_SOFT_BYTES < users._LOCKOUTS_MAX_BYTES, protected


def test_p9_every_admin_counter_decision_goes_through_one_function():
    """Class check (AST over enterprise/users.py): each function that decides an administrator's refusal calls
    `_admin_refusal`, and only the counter helpers pick a network counter, so a new path cannot key on the prefix
    alone."""
    tree = ast.parse((PKG / "enterprise" / "users.py").read_text(encoding="utf-8"))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    pickers = {name for name, fn in funcs.items() if _calls(fn, "_net_counter_key")}
    assert pickers <= {"_admin_counter_keys", "_admin_refusal"}, pickers
    deciders = {name for name, fn in funcs.items() if _calls(fn, "_must_wait")}
    assert deciders == {"_admin_refusal", "reserve_attempt", "login_precheck", "authenticate_local", "check_lockout"}, \
        deciders
    for name in deciders - {"_admin_refusal"}:
        assert _calls(funcs[name], "_admin_refusal"), name


# ---------------------------------------------------------------------------
# F-105: session-bound secret checks reserve before they verify
# ---------------------------------------------------------------------------


def test_f105_no_session_bound_check_reads_the_lockout_then_records_after():
    """Class check (AST): the kit API and the console never pair check_lockout with record_auth_failure; every
    session-bound secret check reserves its try first (reserve_session_secret)."""
    for rel in ("api.py", "setup_console/enterprise_tab.py", "setup_page.py", "web/intake_app.py"):
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        for name in ("check_lockout", "record_auth_failure", "clear_auth_failures"):
            assert not _calls(tree, name), f"{rel} calls {name}"
    def uses(rel: str) -> int:
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        return sum(1 for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "reserve_session_secret")
    assert uses("api.py") == 2                                   # re-enrolment code, password change
    assert uses("setup_console/enterprise_tab.py") == 3          # password change, re-enrolment code, MFA disable


def _parallel(n: int, fn) -> list:
    out: list = [None] * n
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        out[i] = fn(i)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def _slow_counter(monkeypatch, module, name: str) -> list:
    real = getattr(module, name)
    calls: list = []

    def slow(*a, **k):
        calls.append(1)
        time.sleep(0.3)
        return real(*a, **k)
    monkeypatch.setattr(module, name, slow)
    return calls


def test_f105_ten_concurrent_wrong_codes_on_console_mfa_disable_reach_the_check_at_most_lock_max_times(monkeypatch):
    """Before: each request read the lockout before the first failure was written; ten parallel wrong codes were all
    verified (10 > lock_max 5)."""
    u = users.create_user("op_par", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    tok = _session(users.get_user(u["id"]), satisfied=True)
    calls = _slow_counter(monkeypatch, mfa, "verify_user_mfa")

    def one(_i):
        c = _setup_client()
        c.cookies.set(sessions.SESSION_COOKIE, tok)
        return c.post("/auth/mfa/disable", headers=ORIGIN, json={"code": _wrong_code(secret), "password": OP_PW}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)
    assert codes.count(429) >= 5, codes


def test_f105_ten_concurrent_wrong_passwords_on_api_change_password_reach_the_check_at_most_lock_max_times(
        api_app, monkeypatch):
    """Before: ten parallel wrong current passwords were all verified."""
    u = users.create_user("op_pw", "operator", password=OP_PW)
    _toggles()
    tok = _session(u, kind="client")
    calls = _slow_counter(monkeypatch, users, "verify_local_password")

    def one(_i):
        return _api_client(api_app).post("/api/auth/change-password", headers=_h(tok),
                                         json={"current_password": "wrong-password-9",
                                               "new_password": "Zz9-another-river-11"}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)


def test_f105_ten_concurrent_wrong_codes_on_api_re_enrolment_reach_the_check_at_most_lock_max_times(
        api_app, monkeypatch):
    """Before: ten parallel wrong current codes on re-enrolment were all verified."""
    u = users.create_user("op_re", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    calls = _slow_counter(monkeypatch, mfa, "verify_user_mfa")

    def one(_i):
        return _api_client(api_app).post("/api/auth/mfa/enroll", headers=_h(tok),
                                         json={"current_code": _wrong_code(secret)}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)


def test_f105_a_right_secret_gives_its_try_back(api_app):
    u = users.create_user("op_ok", "operator", password=OP_PW)
    _toggles()
    tok = _session(u, kind="client")
    r = _api_client(api_app).post("/api/auth/change-password", headers=_h(tok),
                                  json={"current_password": OP_PW, "new_password": "Zz9-another-river-12"})
    assert r.status_code == 200, r.text
    assert u["id"] not in _lockouts()


# ---------------------------------------------------------------------------
# F-116: outside the admin allow-list a right and a wrong code get the same answer
# ---------------------------------------------------------------------------


def _admin_outside_allowlist() -> tuple[dict, str]:
    admin = users.create_user("root_adm", "administrator", password=ADMIN_PW)
    secret = _enrol(admin["id"])
    pol = _toggles()
    pol["network"]["admin_allowlist"] = ["10.99.0.0/24"]
    policy.save_policy(pol)
    return users.get_user(admin["id"]), secret


def test_f116_kit_api_mfa_verify_outside_the_allowlist_answers_a_right_code_as_a_wrong_one(api_app):
    """Before: a right code from 192.168.1.50 answered 403 admin_ip_denied, a wrong one 401 invalid_mfa_code."""
    admin, secret = _admin_outside_allowlist()
    c = _api_client(api_app, "192.168.1.50")
    right = c.post("/api/auth/mfa/verify", json={"mfa_token": sessions.create_mfa_challenge(admin, "local"),
                                                 "code": mfa.totp_code(secret)})
    wrong = c.post("/api/auth/mfa/verify", json={"mfa_token": sessions.create_mfa_challenge(admin, "local"),
                                                 "code": _wrong_code(secret)})
    assert right.status_code == wrong.status_code == 401
    assert right.content == wrong.content


def test_f116_console_mfa_verify_outside_the_allowlist_answers_a_right_code_as_a_wrong_one():
    """Before: the console answered a right code with 403 {"error": "admin_ip_denied"}, a wrong one with 401."""
    admin, secret = _admin_outside_allowlist()
    c = _setup_client("192.168.1.50")
    right = c.post("/auth/mfa/verify", headers=ORIGIN,
                   json={"mfa_token": sessions.create_mfa_challenge(admin, "local"), "code": mfa.totp_code(secret)})
    wrong = c.post("/auth/mfa/verify", headers=ORIGIN,
                   json={"mfa_token": sessions.create_mfa_challenge(admin, "local"), "code": _wrong_code(secret)})
    assert right.status_code == wrong.status_code == 401
    assert right.content == wrong.content
