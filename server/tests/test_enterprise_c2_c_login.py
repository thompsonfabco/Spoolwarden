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

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import api, config, event_sink, pairing, setup_code, setup_helper, setup_page, trusted
from filament_kit.enterprise import ldap_auth, mfa, policy, rbac, secrets_store, service_accounts, sessions, users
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
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    setup_code.write("13572468")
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
# P7 class: every credential the code mints, against every state change
# ---------------------------------------------------------------------------

CHANGES = ("first_enrolment", "mfa_reset", "role_change", "password_change", "account_disabled",
           "multiuser_login_on", "rbac_on", "mfa_toggle_on", "legacy_device_off", "feature_off")

# Every place in the package that draws a random secret (secrets.token_*), found by the AST walk below, is either a
# credential kind of KINDS or named here as no credential. A new one fails test_p7_every_minted_secret_is_classified.
NOT_CREDENTIALS = {
    "backup.py:_put_spoolman_db": "a temporary file name",
    "bridge/calib3mf.py:run_name": "a print job name",
    "bridge/connection.py:start": "a printer job id",
    "bridge/klipper/manual.py:start": "a printer job id",
    "bridge/manual.py:start": "a printer job id",
    "demo/__init__.py:start": "a temporary file name",
    "enterprise/mfa.py:_hash_recovery_code": "a salt",
    "enterprise/mfa.py:generate_totp_secret": "the second factor's seed (its state is the account's MFA state)",
    "enterprise/oidc_auth.py:build_auth_url": "state, nonce and verifier of one OIDC round trip (10 min, single use, "
                                              "becomes a session that is re-checked)",
    "enterprise/policy.py:_write_atomic_fd": "a temporary file name",
    "enterprise/policy.py:_write_atomic": "a temporary file name",
    "enterprise/root_mfa.py:_key": "the root-only MFA key (root reads it, the kit never does)",
    "enterprise/root_mfa.py:_seal": "a nonce",
    "enterprise/root_mfa.py:issue_enrol_code": "enrol_code",
    "enterprise/saml_auth.py:build_authn_request": "a SAML request id (single use, becomes a re-checked session)",
    "enterprise/saml_auth.py:build_logout_request": "a SAML request id",
    "enterprise/secrets_store.py:_encrypt_with_kek": "a nonce",
    "enterprise/secrets_store.py:prepare_new_kek": "the master key",
    "enterprise/secrets_store.py:_load_or_create_kek": "the master key",
    "enterprise/secrets_store.py:use_credential": "the master key",
    "enterprise/service_accounts.py:create_service_account": "service_account_key",
    "enterprise/sessions.py:create_pkce_code": "pkce_code",
    "enterprise/sessions.py:create_session": "session",
    "enterprise/sessions.py:create_mfa_challenge": "mfa_challenge",
    "enterprise/users.py:_hash_password": "a salt",
    "enterprise/users.py:create_user": "an account id",
    "enterprise/users.py:upsert_external_user": "an account id",
    "enterprise/users.py:new_device_marker": "a counter hint (P9), never accepted as a sign-in",
    "enterprise/mfa.py:issue_enrol_code": "enrol_code",
    "enterprise/mfa.py:generate_recovery_codes": "recovery_code",
    "event_sink.py:new_batch": "a batch id",
    "event_sink.py:begin": "a batch id",
    "events.py:_tmp_name": "a temporary file name",
    "intake.py:read_labels": "a temporary file name",
    "intake.py:take": "a refund ticket of the daily label-read cap (no right)",
    "intake_history.py:record_save": "a history id",
    "intake_history.py:revise": "a history id",
    "pairing.py:_new_token": "device_token",
    "pairing.py:_write_atomic_root": "a temporary file name",
    "profiles/lines.py:new_filament_id": "a filament id",
    "reader_tokens.py:issue": "reader_token",
    "setup_code.py:_hash": "a salt",
    "setup_code.py:take": "a refund ticket of the setup-code lockout (no right)",
    "setup_code.py:_write": "a temporary file name",
    "setup_console/enterprise_tab.py:_oidc_refused": "an error reference",
    "setup_console/enterprise_tab.py:_refuse": "an error reference",
    "setup_console/enterprise_tab.py:_pkce_consent_reply": "the consent record: 5 minutes, bound to the browser; it "
                                                          "becomes a pkce_code, re-checked there",
    "setup_console/enterprise_tab.py:scim_token": "scim_token",
    "station/page.py:make_proof": "a proof nonce of the station's own page",
    "station/page.py:new_ticket": "the station's own LAN page (station process, no Hub or Enterprise right)",
    "station/page.py:open_session": "the station's own LAN page (station process, no Hub or Enterprise right)",
    "station/pair_request.py:run_once": "a pairing request id and nonce (owner approves on the Hub)",
    "station/panel_setup.py:new_token": "the station panel's serial-link token (hardware, no Hub right)",
    "station_requests.py:_ask": "a pairing request id and nonce (owner approves on the Hub)",
    "storage.py:_tmp_name": "a temporary file name",
    "trusted.py:add": "trusted_computer",
    "web/auth.py:hash_passphrase": "a salt",
    "web/auth.py:authorize": "a pending connector approval (10 min, LAN only; becomes an mcp_code)",
    "web/auth.py:login": "mcp_code",
    "web/auth.py:_issue": "mcp_access",
    "camera_ticket.py:issue": "camera ticket: 60 s, issued to a request that already passed the page's checks, "
                              "for one printer's camera only",
    "camera_ticket.py:use_ticket": "camera session: 10 min idle, one printer's camera only",
}

# kind -> {change: "refused" | "downgraded" | "n/a: why it is not a stronger state for it}; "*" is the reason for
# every change not named.
KINDS: dict[str, dict[str, str]] = {
    "session": {"first_enrolment": "refused", "mfa_reset": "downgraded", "role_change": "refused",
                "password_change": "refused", "account_disabled": "refused", "mfa_toggle_on": "downgraded",
                "*": "n/a: a user session is role-checked whatever the toggles (I1)"},
    "seal": {"first_enrolment": "refused", "role_change": "refused", "password_change": "refused",
             "account_disabled": "refused",
             "*": "n/a: a seal only stands beside its session, which is re-checked on every use"},
    "pkce_code": {"first_enrolment": "refused", "role_change": "refused", "password_change": "refused",
                  "account_disabled": "refused", "mfa_toggle_on": "downgraded",
                  "*": "n/a: gives a user session, re-checked like any other (I1)"},
    "mfa_challenge": {"mfa_reset": "refused", "account_disabled": "refused",
                      "*": "n/a: 180 s, single use; the session it gives is re-checked"},
    "recovery_code": {"mfa_reset": "refused", "*": "n/a: part of the account's second factor"},
    "enrol_code": {"first_enrolment": "refused",
                   "*": "n/a: single use, 15 minutes, spent from a user session that is re-checked"},
    "mcp_code": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                 "*": "n/a: no user behind a connector grant but its approver"},
    "mcp_access": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                   "*": "n/a: no user behind a connector grant but its approver"},
    "mcp_refresh": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                    "*": "n/a: no user behind a connector grant but its approver"},
    "device_token": {"multiuser_login_on": "refused", "legacy_device_off": "refused", "rbac_on": "downgraded",
                     "*": "n/a: no user behind a device token"},
    "station_token": {"rbac_on": "downgraded",
                      "*": "n/a: no user behind it; its role is read from the policy on every call (I3)"},
    "service_account_key": {"account_disabled": "refused", "role_change": "refused",
                            "*": "n/a: its own role, checked with its owner's on every use"},
    "trusted_computer": {"multiuser_login_on": "refused", "feature_off": "refused",
                         "*": "n/a: stands in for the setup code only, never for a user"},
    "scim_token": {"feature_off": "refused", "*": "n/a: a provisioning bearer, no user behind it"},
    "reader_token": {"multiuser_login_on": "downgraded", "rbac_on": "downgraded",
                     "*": "n/a: no user behind it; the web unit's calls for it get the reader role (E14)"},
}
# a mint site that makes more than one kind: a session (and the seal root sets on it), a pairing token (device or
# station scope), the connector's token pair
_SITE_KINDS = {"session": ("session", "seal"), "device_token": ("device_token", "station_token"),
               "mcp_access": ("mcp_access", "mcp_refresh")}


def _mint_sites() -> dict[str, int]:
    """module:function -> line of every call to secrets.token_urlsafe/token_hex/token_bytes in the package."""
    out: dict[str, int] = {}

    def walk(node, rel: str, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, rel, child.name)        # the innermost function names the site
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr in ("token_urlsafe", "token_hex", "token_bytes")
                    and ast.unparse(child.func.value) == "secrets"):
                out.setdefault(f"{rel}:{fn}", child.lineno)
            walk(child, rel, fn)

    for path in sorted(PKG.rglob("*.py")):
        walk(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(PKG).as_posix(), "<module>")
    return out


def test_p7_every_minted_secret_is_classified_and_every_kind_decided_for_every_change():
    """Completeness (AST over the package): a new place that mints a secret fails until it is a KINDS entry (with
    every state change decided) or a named non-credential; a stale entry fails too."""
    sites = _mint_sites()
    missing = sorted(set(sites) - set(NOT_CREDENTIALS))
    stale = sorted(set(NOT_CREDENTIALS) - set(sites))
    assert not missing, f"unclassified secret mints: {missing}"
    assert not stale, f"classified mints no longer in the code: {stale}"
    kinds = set()
    for v in NOT_CREDENTIALS.values():
        kinds.update(_SITE_KINDS.get(v, (v,)) if " " not in v else ())
    assert kinds == set(KINDS), (kinds ^ set(KINDS))
    for kind, rows in KINDS.items():
        for change in CHANGES:
            got = rows.get(change, rows.get("*", ""))
            assert got in ("refused", "downgraded") or got.startswith("n/a: "), (kind, change)


_RUN = sorted((k, ch) for k, rows in KINDS.items() for ch in CHANGES if rows.get(ch) in ("refused", "downgraded"))


def _user(name: str, role: str = "operator") -> dict:
    return users.create_user(name, role, password=OP_PW)


def _apply(change: str, u: dict) -> None:
    """Move the account `u` (or the policy) to the stronger state `change`."""
    if change == "first_enrolment":
        _enrol(u["id"])
        sessions.confirm_mfa_enrolment(u["id"], "ses_elsewhere")      # enrolled from another session
    elif change == "mfa_reset":
        users.set_user_mfa(u["id"], False, "", [], 0)
        mfa.reset_user_mfa_state(u["id"])
    elif change == "role_change":
        if rbac.is_admin_role(u.get("role", "")):
            users.update_user(u["id"], role="viewer")
        else:
            _toggles(mfa_require_admins=True)
            users.update_user(u["id"], role="administrator")
    elif change == "password_change":
        users.set_password(u["id"], "Zz9-another-river-77")
    elif change == "account_disabled":
        users.update_user(u["id"], active=False)
    elif change == "mfa_toggle_on":
        _toggles(mfa_enabled=True)
    else:
        raise AssertionError(change)


def _keep_admin(tag: str) -> None:
    users.create_user(f"keep_{tag}", "administrator", password=ADMIN_PW)


def _sc_session(change: str) -> str:
    u = _user(f"s_{change[:9]}")
    _keep_admin(change[:6])
    if change == "mfa_reset":
        _enrol(u["id"])
        _toggles(mfa_enabled=True)
        tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    else:
        _toggles()
        tok = _session(u, kind="client")
    _apply(change, users.get_user(u["id"]))
    got = sessions.validate_session(tok)
    return "refused" if got is None else ("downgraded" if got["mfa_enroll_required"] else "kept")


def _sc_seal(change: str) -> str:
    u = _user(f"z_{change[:9]}")
    _keep_admin("z" + change[:6])
    _toggles()
    r = setup_helper.handle({"op": "enterprise_auth_local", "username": u["username"], "password": OP_PW,
                             "client": "loopback"})
    assert r.get("ok"), r
    enterprise_seal.second_step(u["id"])        # no seal on a password alone: the factor root holds, checked by root
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="browser", auth_method="local",
                                     **_kw(sessions.create_session, mfa_satisfied=False))
    setup_helper.handle({"op": "session_seal", "token": tok})
    assert sessions.sealed_session(tok) is not None
    _apply(change, users.get_user(u["id"]))
    return "refused" if sessions.sealed_session(tok) is None else "kept"


def _pkce_pair() -> tuple[str, str]:
    import base64
    import hashlib
    verifier = "w" * 50
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _sc_pkce(change: str) -> str:
    u = _user(f"p_{change[:9]}")
    _keep_admin("p" + change[:6])
    _toggles()
    verifier, ch = _pkce_pair()
    code = sessions.create_pkce_code(u, "pc-sync", ch, "http://127.0.0.1:5000/cb",
                                     **_kw(sessions.create_pkce_code, mfa_satisfied=False))
    _apply(change, users.get_user(u["id"]))
    try:
        tok, _ = sessions.exchange_pkce_code(code, verifier, "pc-sync", "http://127.0.0.1:5000/cb")
    except sessions.SessionError:
        return "refused"
    got = sessions.validate_session(tok)
    return "refused" if got is None else ("downgraded" if got["mfa_enroll_required"] else "kept")


def _sc_mfa_challenge(change: str, app) -> str:
    u = _user(f"c_{change[:9]}")
    secret = _enrol(u["id"])
    _keep_admin("c" + change[:6])
    _toggles()
    tok = sessions.create_mfa_challenge(users.get_user(u["id"]), "local")
    _apply(change, users.get_user(u["id"]))
    r = _api_client(app).post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": mfa.totp_code(secret)})
    return "refused" if r.status_code in (401, 403) else "kept"


def _sc_recovery(change: str) -> str:
    u = _user("r_reset")
    codes, hashes = mfa.generate_recovery_codes()
    users.set_user_mfa(u["id"], True, secrets_store.encrypt_secret(f"mfa:{u['id']}", mfa.generate_totp_secret()),
                       hashes, last_step=0)
    _apply(change, u)
    return "refused" if not mfa.verify_user_mfa(u["id"], codes[0]) else "kept"


def _sc_enrol_code(change: str, app) -> str:
    u = _user("e_code")
    _toggles()
    code, _ = mfa.issue_enrol_code(u["id"])
    _apply(change, u)
    tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    r = _api_client(app).post("/api/auth/mfa/enroll", headers=_h(tok), json={"enrol_code": code})
    return "refused" if r.status_code == 403 else "kept"


def _web_token() -> str:
    return pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)


def _mcp_grant(tmp: Path, flag: dict, approved_by: str = "", approver_ok=None):
    from mcp.shared.auth import OAuthClientInformationFull

    from filament_kit.web import auth
    store = auth.Store(tmp / "web" / "oauth.json")
    cb = "https://claude.ai/api/mcp/auth_callback"
    store.d["clients"]["cid"] = OAuthClientInformationFull(client_id="cid", redirect_uris=[cb]).model_dump(mode="json")
    prov = auth.Provider(store, "https://mcp.example.test/filament",
                         **_kw(auth.Provider, admin_required=lambda: flag["on"], approver_ok=approver_ok))
    code = "code-" + (approved_by or "none")
    store.d["codes"][auth._h(code)] = {"scopes": ["filament"], "expires_at": time.time() + 300, "client_id": "cid",
                                       "code_challenge": "x", "redirect_uri": cb,
                                       "redirect_uri_provided_explicitly": True, "resource": None,
                                       **({"approved_by": approved_by, "approved_at": time.time()}
                                          if approved_by else {})}
    client = asyncio.run(prov.get_client("cid"))
    return prov, client, code


def _hub_approver(app):
    """The web unit's real question to the Hub (web.app.hub_approver_ok's call), through the kit API."""
    web = _web_token()

    def ok(user_id: str, approved_at: float = 0.0) -> bool:
        r = _api_client(app).post("/api/auth/approver", headers=_h(web),
                                  json={"user_id": user_id, "approved_at": approved_at})
        return r.status_code == 200 and r.json().get("approver") is True
    return ok


def _sc_mcp(kind: str, change: str, tmp: Path, app) -> str:
    from mcp.server.auth.provider import TokenError
    flag = {"on": change != "multiuser_login_on"}
    _toggles(multiuser_login=flag["on"])
    boss = users.create_user("approver", "administrator", password=ADMIN_PW)
    _keep_admin("m")
    approved = "" if change == "multiuser_login_on" else boss["id"]
    prov, client, code = _mcp_grant(tmp, flag, approved, _hub_approver(app))

    async def run() -> str:
        tokens = None
        if kind != "mcp_code":
            tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        if change == "multiuser_login_on":
            flag["on"] = True
            _toggles(multiuser_login=True)
        else:
            _apply(change, users.get_user(boss["id"]))
        prov._approvers.clear() if hasattr(prov, "_approvers") else None
        if kind == "mcp_code":
            ac = await prov.load_authorization_code(client, code)
            if ac is None:
                return "refused"
            try:
                await prov.exchange_authorization_code(client, ac)
            except TokenError:
                return "refused"
            return "kept"
        if kind == "mcp_access":
            return "refused" if await prov.load_access_token(tokens.access_token) is None else "kept"
        return "refused" if await prov.load_refresh_token(client, tokens.refresh_token) is None else "kept"

    return asyncio.run(run())


def _sc_device(change: str, app) -> str:
    users.create_user("boss_d", "administrator", password=ADMIN_PW)
    dev = pairing.redeem_code(pairing.issue("Shop phone").code)
    c = TestClient(app, raise_server_exceptions=False)
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = False
    policy.save_policy(pol)
    assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1}).status_code == 404
    if change == "multiuser_login_on":
        _toggles(allow_legacy_device_tokens=False)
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


def _sc_station(change: str, app) -> str:
    users.create_user("boss_s", "administrator", password=ADMIN_PW)
    station = pairing.redeem_code(pairing.issue("station", scope="station").code)
    _toggles()
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/station/save", headers=_h(station), json={}).status_code != 403
    pol = policy.load_policy()
    pol["devices"]["station_role"] = "viewer"
    policy.save_policy(pol)
    return "downgraded" if c.post("/api/station/save", headers=_h(station), json={}).status_code == 403 else "kept"


def _sc_service_account(change: str) -> str:
    owner = users.create_user("sa_owner", "administrator", password=ADMIN_PW)
    _keep_admin("sa")
    _toggles()
    raw, _acc = service_accounts.create_service_account("ci-bot", "administrator", owner_id=owner["id"])
    assert service_accounts.verify_token(raw) is not None
    _apply(change, users.get_user(owner["id"]))
    return "refused" if service_accounts.verify_token(raw) is None else "kept"


def _sc_trusted(change: str) -> str:
    users.create_user("boss_t", "administrator", password=ADMIN_PW)
    if not trusted.enabled():
        trusted.set_enabled(True)
    got = trusted.add("bench pc", "10.0.0.9")
    assert got is not None
    if change == "multiuser_login_on":
        _toggles()
    else:
        trusted.set_enabled(False)
    try:
        setup_helper._access({"op": "check", "code": trusted.PREFIX + got[1], "client": "10.0.0.9"})
    except setup_helper.Refused:
        return "refused"
    return "kept"


def _sc_scim(change: str) -> str:
    pol = _toggles(scim_enabled=True)
    tok = "fkscim_" + "x" * 40
    users.set_secret("scim_token", tok)
    c = _setup_client()
    before = c.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tok}"}).status_code
    pol["toggles"]["scim_enabled"] = False
    policy.save_policy(pol)
    after = c.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tok}"}).status_code
    return "refused" if after in (401, 403, 404) and before != after else f"kept ({before}->{after})"


def _reader_call(app, method: str, path: str, reader: str = "r1", **kw):
    hdr = {**_h(_WEB.setdefault("tok", _web_token())), **({"X-Spoolwarden-Reader": reader} if reader else {})}
    return TestClient(app, raise_server_exceptions=False).request(method, path, headers=hdr, **kw)


_WEB: dict = {}


def _sc_reader(change: str, app) -> str:
    """A Printer Station reader's call, made by the web unit for it, before and after the change."""
    _WEB.clear()
    users.create_user("boss_r", "administrator", password=ADMIN_PW)
    before = _reader_call(app, "GET", "/api/spools/low").status_code
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True} if change == "multiuser_login_on" else {"rbac": True})
    policy.save_policy(pol)
    after = _reader_call(app, "GET", "/api/spools/low")
    reader_ok = _reader_call(app, "GET", "/api/printers").status_code
    if before != 403 and after.status_code == 403 and reader_ok != 403:
        return "downgraded"
    return f"kept ({before}->{after.status_code}, printers {reader_ok})"


@pytest.mark.parametrize("kind,change", _RUN, ids=[f"{k}-{c}" for k, c in _RUN])
def test_p7_credential_minted_before_a_change_is_refused_or_downgraded_after_it(kind, change, api_app, tmp_path):
    """Before (8a420c13c): a password-only session, its seal and a PKCE code survived the first enrolment; connector
    grants survived multi-user login and their approver's demotion; a service-account key survived its owner's."""
    if kind == "session":
        got = _sc_session(change)
    elif kind == "seal":
        got = _sc_seal(change)
    elif kind == "pkce_code":
        got = _sc_pkce(change)
    elif kind == "mfa_challenge":
        got = _sc_mfa_challenge(change, api_app)
    elif kind == "recovery_code":
        got = _sc_recovery(change)
    elif kind == "enrol_code":
        got = _sc_enrol_code(change, api_app)
    elif kind.startswith("mcp_"):
        got = _sc_mcp(kind, change, tmp_path, api_app)
    elif kind == "device_token":
        got = _sc_device(change, api_app)
    elif kind == "station_token":
        got = _sc_station(change, api_app)
    elif kind == "service_account_key":
        got = _sc_service_account(change)
    elif kind == "trusted_computer":
        got = _sc_trusted(change)
    elif kind == "scim_token":
        got = _sc_scim(change)
    elif kind == "reader_token":
        got = _sc_reader(change, api_app)
    else:
        raise AssertionError(kind)
    assert got == KINDS[kind][change], (kind, change, got)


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
# F-064 round 2: the kit API enrolment still reaches the root helper's MFA-marker write
# ---------------------------------------------------------------------------


def test_f064_kit_api_confirm_reaches_the_helpers_marker_write(api_app, monkeypatch):
    """Round 2 (a6c): on 7d2a94ed2 the enrolling session was refused by the helper (401 "enterprise session
    required") because the account was enrolled before the session was marked; the /etc marker was not written."""
    u = users.create_user("op_h", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    replies: list = []

    def helper(req):
        reply = setup_helper.handle(dict(req))
        replies.append((req.get("op"), reply))
        return reply
    monkeypatch.setattr(api, "_call_setup_helper", helper)
    c = _api_client(api_app)
    tok = c.post("/api/auth/login", json={"username": "op_h", "password": OP_PW}).json()["token"]
    from filament_kit.enterprise import root_mfa
    code, _ = root_mfa.issue_enrol_code(u["id"])        # the helper checks the enrolment code in root's store
    en = c.post("/api/auth/mfa/enroll", headers=_h(tok), json={"enrol_code": code})
    assert en.status_code == 200, en.text
    cf = c.post("/api/auth/mfa/confirm", headers=_h(tok), json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text
    # the helper made the seed, so the helper's confirm takes the code and writes the account record's marker
    confirmed = [r for op, r in replies if op == "enterprise_mfa_enrol_confirm"]
    assert confirmed and all(r.get("ok") and r.get("enrolled") is True for r in confirmed), confirmed
    record = next(r for r in users._parse_users_xml(users._read_nofollow(users._users_path())) if r["id"] == u["id"])
    assert record.get("mfa_enabled") is True
    assert c.get("/api/auth/me", headers=_h(tok)).status_code == 200


# ---------------------------------------------------------------------------
# F-069 (P7): connector grants approved before multi-user login, or by an approver no longer an administrator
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


def test_f069_a_demoted_approvers_grant_is_refused(tmp_path, api_app):
    """Round 2 (a8): on 7d2a94ed2 any non-empty approved_by passed; approving as boss and demoting boss to viewer
    left the access token valid."""
    pytest.importorskip("mcp")
    _toggles()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _keep_admin("f069")
    flag = {"on": True}
    prov, client, code = _mcp_grant(tmp_path, flag, boss["id"], _hub_approver(api_app))

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        assert await prov.load_access_token(tokens.access_token) is not None
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        again = await prov.exchange_refresh_token(client, rt, [])       # refreshes keep the approver
        assert await prov.load_access_token(again.access_token) is not None
        users.update_user(boss["id"], role="viewer")
        prov._approvers.clear() if hasattr(prov, "_approvers") else None
        assert await prov.load_access_token(again.access_token) is None
        assert await prov.load_refresh_token(client, again.refresh_token) is None

    asyncio.run(run())


def test_f069_only_the_web_unit_may_ask_about_an_approver(api_app):
    boss = users.create_user("boss2", "administrator", password=ADMIN_PW)
    _toggles()
    phone = pairing.redeem_code(pairing.issue("phone").code)
    c = _api_client(api_app)
    assert c.post("/api/auth/approver", headers=_h(phone), json={"user_id": boss["id"]}).status_code == 403
    assert c.post("/api/auth/approver", json={"user_id": boss["id"]}).status_code == 401
    assert c.post("/api/auth/approver", headers=_h(_web_token()), json={"user_id": boss["id"]}).json() == \
        {"approver": True}


def test_f069_login_page_records_the_approvers_account_id_and_the_app_wires_the_check(tmp_path):
    pytest.importorskip("mcp")
    from urllib.parse import parse_qs, urlparse

    from filament_kit.web import app as web_app
    from filament_kit.web import auth
    public, origin, home = "https://mcp.example.test/filament", "https://mcp.example.test", ("192.168.1.20", 50000)
    passfile = tmp_path / "web_passphrase"
    passfile.write_text(auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    store = auth.Store(tmp_path / "web" / "oauth.json")
    routes = auth.login_routes(store, public, passfile, lan_cidrs=["192.168.1.0/24"], lockout=auth.Lockout(),
                               admin_required=lambda: True, admin_check=lambda u, p, c, ip: {"id": "usr_boss"})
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
    assert store.d["codes"][auth._h(code)].get("approved_by") == "usr_boss"
    src = (PKG / "web" / "app.py").read_text(encoding="utf-8")
    assert "admin_required=enterprise_login_required" in src and "approver_ok=" in src
    assert "hub_admin_approval" in src and callable(getattr(web_app, "hub_approver_ok", None))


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
            worst["known:" + users._device_key(uid, f"device-marker-{a}-{n}")] = [now]
        worst[users._known_lane_key(uid)] = stamps(users._known_lane_fails_cap())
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
    assert pickers <= {"_admin_counter_keys", "_admin_refusal", "reserve_attempt"}, pickers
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
# E14: reader tokens get the reader role; a grant ends at once with its approver's sessions
# ---------------------------------------------------------------------------


def test_e14_calls_for_a_reader_are_held_to_the_reader_role(api_app):
    """Before (e3903f0ca): the web unit's calls for a reader had the web unit's whole role; a spool read for a reader
    passed under multi-user login."""
    users.create_user("boss_e", "administrator", password=ADMIN_PW)
    _toggles()
    _WEB.clear()
    r = _reader_call(api_app, "GET", "/api/spools/low")
    assert r.status_code == 403 and "spools.inventory" in r.json()["message"], r.text
    assert _reader_call(api_app, "GET", "/api/printers").status_code != 403
    assert _reader_call(api_app, "POST", "/api/printers/p1/slots/A1/load", json={"spool": 1}).status_code != 403
    # the web unit's own calls (no reader named) keep the web unit's role
    assert _reader_call(api_app, "GET", "/api/spools/low", reader="").status_code != 403
    assert rbac.get_role("device-reader")["functions"] == {"printers.manage": rbac.RO, "printers.slots": rbac.RW}


def test_e14_the_reader_api_names_its_reader_on_every_kit_call(monkeypatch):
    """Before: web/reader.py called the kit API as the web unit, naming no reader."""
    from filament_kit.web import reader, slots
    sent: list = []
    monkeypatch.setattr(slots, "_http_json", lambda req, timeout, ctx: sent.append(dict(req.header_items())) or {})
    kit = slots.KitApi(base_url="http://127.0.0.1:1")
    monkeypatch.setattr(kit, "_token", lambda: "tok")
    rk = kit.for_reader("r7")
    rk.get("/api/printers")
    rk.post("/api/printers/p1/slots/A1/load", {})
    assert [h.get("X-spoolwarden-reader") for h in sent] == ["r7", "r7"], sent
    tree = ast.parse(Path(reader.__file__).read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Reader")
    direct = sorted({fn.name for fn in cls.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for n in ast.walk(fn) if isinstance(n, ast.Attribute) and n.attr == "kit_bridge"})
    assert direct == ["__init__", "_hand_over", "_kit"], direct      # every handler goes through _kit


def test_e14_a_grant_ends_at_once_when_the_hub_revokes_its_approvers_sessions(tmp_path, api_app):
    """Before: the approver's answer was kept 60 s and knew nothing of revoked sessions; revoking every session of the
    approver (or disabling the approver) left the grant working."""
    pytest.importorskip("mcp")
    from filament_kit.web import auth
    _toggles()
    boss = users.create_user("boss_g", "administrator", password=ADMIN_PW)
    _keep_admin("e14")
    flag = {"on": True}
    prov, client, code = _mcp_grant(tmp_path, flag, boss["id"], _hub_approver(api_app))

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        assert await prov.load_access_token(tokens.access_token) is not None
        sessions.revoke_user_sessions(boss["id"])
        assert await prov.load_access_token(tokens.access_token) is None       # no cache to wait out
        assert await prov.load_refresh_token(client, tokens.refresh_token) is None

    asyncio.run(run())
    assert 0 <= auth.APPROVER_TTL <= 60


# ---------------------------------------------------------------------------
# Round 2 (P9): directory administrators, the known lane, a new address of a known device
# ---------------------------------------------------------------------------

DN = "uid=lalice,ou=people,dc=example,dc=test"
LDAP_PW = "AD-Password-2026!"


def _ldap_admin(monkeypatch) -> tuple[dict, dict]:
    pol = _toggles(ldap_sso=True)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    admin = users.upsert_external_user("ldap", DN, "lalice", "operator")
    users.update_user(admin["id"], role="administrator")          # a Hub-given administrator role
    _keep_admin("ldap")

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        if uname != "lalice":
            raise ldap_auth.LdapError("Invalid username or password")
        if before_bind is not None:
            before_bind(DN)
        if password != LDAP_PW:
            raise ldap_auth.LdapError("Invalid username or password")
        return {"external_id": DN, "username": "lalice", "role": "operator", "display_name": "", "email": ""}
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake)
    return users.get_user(admin["id"]), policy.load_policy()


def _ldap_try(pol: dict, client: str, password: str = "wrong-password-1") -> str:
    """'in' (right password, reservations cleared as a full login does), 'wrong' (counted), 'locked' (refused)."""
    try:
        _ext, res = users.authenticate_ldap_locked("lalice", password, pol["ldap"], policy=pol, client=client,
                                                   tarpit=False)
    except users.AuthError as e:
        return "locked" if e.reason == "locked" else "wrong"
    users.clear_reservations(res, client)
    return "in"


def test_f067_ldap_administrator_reaches_the_account_ceiling(monkeypatch):
    """Round 2 (a1): a directory administrator's counters were typed-name and entry keys, never the account's, so no
    ceiling applied: 2880 of 2880 wrong tries a day from 17 networks were tried."""
    _admin, pol = _ldap_admin(monkeypatch)
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    start, tried = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        tried += _ldap_try(pol, f"2001:db8:{(step // 30) % 17:x}::7") == "wrong"
    assert tried < 720, tried


def test_f068_ldap_administrator_keeps_its_known_address(monkeypatch):
    """Round 2 (a2): the known markers were written under the account id and looked up under the name key: the
    directory administrator at its own known 192.0.2.10 got in 3 of 144 times with an attacker at 192.0.2.9."""
    admin, pol = _ldap_admin(monkeypatch)
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    users.remember_network(admin["id"], "192.0.2.10")
    start, admin_in = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        _ldap_try(pol, "192.0.2.9")
        if step % 600 == 0:
            admin_in += _ldap_try(pol, "192.0.2.10", LDAP_PW) == "in"
    assert admin_in == 144, admin_in


def test_f067_known_lane_is_never_refused_by_outside_guessers(api_app):
    """Before: 85 failures from 17 outside networks made the ceiling refuse a correct try from a new network inside
    web.lan."""
    admin = users.create_user("chief_h", "administrator", password=ADMIN_PW)
    pol = _toggles()
    for n in range(17):
        for _ in range(5):
            _reserve(admin["id"], pol, f"2001:db8:c:{n:x}::7")
    assert users.login_precheck(user_id=admin["id"], client="2001:db8:d::7", policy=pol)[0] is True
    r = _api_client(api_app, "10.1.2.3").post("/api/auth/login", json={"username": "chief_h", "password": ADMIN_PW})
    assert r.status_code == 200, r.text


def test_f067_allowlist_networks_reach_their_own_ceiling(monkeypatch):
    """Round 2 (a4): allow-list networks kept their own counters and skipped the ceiling: a round robin over 34 /24s
    of 172.16.0.0/16 got 2880 of 2880 tries a day."""
    admin = users.create_user("chief_i", "administrator", password=ADMIN_PW)
    pol = _toggles()
    pol["network"]["admin_allowlist"] = ["172.16.0.0/16"]
    policy.save_policy(pol)
    pol = policy.load_policy()
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    start, accepted = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        accepted += _reserve(admin["id"], pol, f"172.16.{(step // 30) % 34}.7") is not None
    assert accepted < 720, accepted


@pytest.mark.parametrize("known,now_at,attacker", [
    ("192.0.2.10", "192.0.2.12", ["192.0.2.9"]),                                          # IPv4 DHCP
    ("2001:db8:1:2::10", "2001:db8:1:2::11", [f"2001:db8:1:2::{i:x}" for i in range(100, 160)]),   # IPv6 temporary
])
def test_f068_a_known_device_on_a_new_address_in_its_network_is_not_kept_out(monkeypatch, known, now_at, attacker):
    """Before: a new address inside a proven network fell to the network counter: 1 or 3 of 144.
    The device marker a full sign-in gave the client keeps it apart from the other hosts of that network."""
    admin = users.create_user("chief_j", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users, "time", clock)
    device = users.new_device_marker()
    users.remember_network(admin["id"], known, device)
    start, admin_in, attacker_tries = clock.now, 0, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        attacker_tries += _reserve(admin["id"], pol, attacker[(step // 30) % len(attacker)]) is not None
        if step % 600 == 0:
            try:
                stamp = users.reserve_attempt(admin["id"], admin=True, policy=pol, client=now_at, sleep=False,
                                              device=device)
            except users.AuthError:
                continue
            users.refund_attempt(admin["id"], stamp, clear=True, client=now_at)
            admin_in += 1
    assert admin_in == 144, admin_in
    assert attacker_tries < 720, attacker_tries


def test_f068_device_marker_is_given_at_a_full_sign_in_and_honoured_on_every_interface(api_app):
    """The kit API returns `device_marker` once and accepts it in the device header; the Setup Console sets it as a
    cookie. A stolen marker alone buys nothing: its own counter holds it to `lock_max`."""
    admin = users.create_user("chief_k", "administrator", password=ADMIN_PW)
    pol = _toggles()
    c = _api_client(api_app, "192.0.2.10")
    body = c.post("/api/auth/login", json={"username": "chief_k", "password": ADMIN_PW}).json()
    marker = body.get("device_marker")
    assert marker and users.clean_device_marker(marker) == marker
    again = c.post("/api/auth/login", json={"username": "chief_k", "password": ADMIN_PW},
                   headers={users.DEVICE_HEADER: marker}).json()
    assert "device_marker" not in again
    s = _setup_client("192.168.1.20")
    r = s.post("/auth/login", headers=ORIGIN, json={"username": "chief_k", "password": ADMIN_PW})
    assert r.status_code == 200 and users.DEVICE_COOKIE in r.headers.get("set-cookie", "")
    for n in range(5):
        _reserve_dev = users.reserve_attempt(admin["id"], admin=True, policy=pol, client=f"192.0.2.{50 + n}",
                                             sleep=False, device=marker)
        assert _reserve_dev
    with pytest.raises(users.AuthError):
        users.reserve_attempt(admin["id"], admin=True, policy=pol, client="192.0.2.60", sleep=False, device=marker)


# ---------------------------------------------------------------------------
# F-105 completeness: every secret check reserves first
# ---------------------------------------------------------------------------

SECRET_CHECKS = ("verify_user_mfa", "verify_local_password", "consume_enrol_code", "verify_totp", "check_passphrase")
RESERVATIONS = ("reserve_attempt", "reserve_session_secret", "attempt")
# secret checks with a reason not to reserve
UNRESERVED_OK = {
    ("api.py", "_do_confirm", "verify_totp"): "the code of the secret this caller was just given (enrolment)",
    ("setup_console/enterprise_tab.py", "mfa_confirm_post", "verify_totp"): "the code of the secret this caller was "
                                                                            "just given (enrolment)",
}


def _unreserved_checks(source: str, rel: str) -> tuple[int, list[str]]:
    """(secret checks seen, those with no reservation earlier in their function or an enclosing one)."""
    bad: list[str] = []
    seen = 0

    def walk(node, stack):
        nonlocal seen
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, stack + [child])
                continue
            if isinstance(child, ast.Attribute) and child.attr in SECRET_CHECKS and stack:
                seen += 1
                reserved = any(isinstance(n, ast.Attribute) and n.attr in RESERVATIONS and n.lineno < child.lineno
                               for f in stack for n in ast.walk(f))
                if not reserved and (rel, stack[-1].name, child.attr) not in UNRESERVED_OK:
                    bad.append(f"{rel}:{child.lineno} {stack[-1].name} {child.attr}")
            walk(child, stack)
    walk(ast.parse(source), [])
    return seen, bad


def test_f105_every_secret_check_reserves_its_try_in_the_same_function_before_it():
    """Class check (AST over the kit API, the Setup Console, the setup page and the web unit): each reference to a
    secret check (called, or handed to a thread) has a reservation earlier in its function or an enclosing one. A new
    route that verifies a code or a password without reserving fails here (shown on a made-up route below).
    setup_helper.py is group b's (X-c-07)."""
    files = ["api.py", "setup_page.py", *[f"setup_console/{p.name}" for p in (PKG / "setup_console").glob("*.py")],
             *[f"web/{p.name}" for p in (PKG / "web").glob("*.py")]]
    total, bad = 0, []
    for rel in files:
        seen, missing = _unreserved_checks((PKG / rel).read_text(encoding="utf-8"), rel)
        total += seen
        bad += missing
    assert total >= 10, total
    assert not bad, bad
    new_route = chr(10).join([
        "async def new_route(request):",
        "    def _do():",
        "        if not enterprise.mfa.verify_user_mfa(uid, code):",
        "            enterprise.users.record_auth_failure(name, ip)",
    ])
    assert _unreserved_checks(new_route, "api.py")[1] == ["api.py:3 _do verify_user_mfa"]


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
