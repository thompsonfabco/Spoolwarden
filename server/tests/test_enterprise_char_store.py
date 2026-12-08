"""Start-tip (5c051b216) characterisation tests for Enterprise sign-in state, driven through public surfaces.

Pins lockouts and what a good sign-in clears, single-use tokens and codes, the per-user session cap and
revocation on disable, service-account verification boundaries, and the audit event hash chain.
Behaviour is reached through the kit API (`/api/auth/*`), the Hub Setup Console (`/auth/*`), the root
helper's enrolment operations behind them, and the event store's public API. Accounts are seeded with the
account functions whose signatures are the same on every Enterprise tip, and nothing here touches how a
tip keeps its state, so the same file runs on the start tip and on the merged tip.
"""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import (
    api,
    audit_read,
    config,
    event_kinds,
    event_sink,
    events,
    pairing,
    helper as setup_helper,
    setup_page,
)
from spoolwarden.enterprise import mfa, policy, root_mfa, service_accounts, sessions, users
from spoolwarden.inventory_client import InventoryClient

ORIGIN = {"Origin": "https://workshop-hub:8710"}
USR_ID_RE = re.compile(r"^usr_[0-9a-f]{16}$")
SES_ID_RE = re.compile(r"^ses_[0-9a-f]{16}$")
SA_ID_RE = re.compile(r"^sa_[0-9a-f]{16}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

OP_PW = "Lm2-violet-anchor-77"
ADMIN_PW = "Tq7-zebra-lantern-91"
REDIR = "http://127.0.0.1:43210/cb"


@pytest.fixture(autouse=True)
def enterprise_store_env(request, tmp_path, monkeypatch):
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
    sessions.clear_rate_limits()
    event_sink.set_sink(event_sink.StoreSink())
    yield
    if not hasattr(api, "_call_setup_helper"):
        from spoolwarden.enterprise.auth import helper_client

        helper_client.set_transport(None)
    event_sink.set_sink(None)
    sessions.clear_rate_limits()


@pytest.fixture
def api_app(spoolman_url):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _enable_policy(**toggle_overrides) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **toggle_overrides})
    policy.save_policy(pol)
    return pol


def _wire_helper(monkeypatch, handler) -> None:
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


def _api_client(app, ip: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(ip, 1234), base_url="https://workshop-hub:8710")


def _hub_client(ip: str = "127.0.0.1") -> TestClient:
    page = setup_page.SetupPage(helper=_real_helper_call, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(ip, 1234), base_url="https://workshop-hub:8710")


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _login(c: TestClient, username: str, password: str, **extra):
    return c.post("/api/auth/login", json={"username": username, "password": password, **extra})


def _audit_events(kind: str) -> list[dict]:
    evs = events.read(since=0, limit=1000, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [e for e in evs if e["kind"] == kind]


def _last_failure_reason() -> str:
    return _audit_events("auth.login_failed")[-1]["data"]["reason"]


def _enrol_totp(api_app, username: str, password: str, ip: str = "127.0.0.9") -> tuple[str, list[str]]:
    """Enrol an authenticator through the surfaces: sign in on the kit API, take an enrolment code from the root
    helper, and walk /api/auth/mfa/enroll and /api/auth/mfa/confirm. Returns (seed, recovery codes)."""
    _enable_policy(mfa_enabled=True)
    c = _api_client(api_app, ip)
    r_in = _login(c, username, password)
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


def _pkce_pair(verifier: str) -> tuple[str, str]:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _mint_pkce_code(hub: TestClient, challenge: str) -> str:
    """A signed-in console client walks /auth/client-login and its consent page; returns the code the client gets."""
    r_cl = hub.get(
        f"/auth/client-login?redirect_uri={REDIR}&code_challenge={challenge}&code_challenge_method=S256"
        "&state=st&client_type=pc-sync",
        follow_redirects=False,
    )
    assert r_cl.status_code == 302, r_cl.text
    rec_id = parse_qs(urlparse(r_cl.headers["location"]).query)["id"][0]
    r_ok = hub.post("/auth/client-login/consent", headers=ORIGIN, data={"id": rec_id}, follow_redirects=False)
    assert r_ok.status_code == 302, r_ok.text
    return parse_qs(urlparse(r_ok.headers["location"]).query)["code"][0]


# ---------------------------------------------------------------------------
# 1. Prefixed entity IDs and token prefixes
# ---------------------------------------------------------------------------


def test_prefixed_entity_ids_and_token_prefixes(api_app, monkeypatch):
    """Users, sessions, and service accounts emit prefixed 16-hex IDs; sessions, challenges and service-account
    tokens carry their typed prefixes on the kit API."""
    _enable_policy()
    _wire_helper(monkeypatch, _real_helper_call)
    u = users.create_user("alice", "operator", password=OP_PW)
    assert USR_ID_RE.fullmatch(u["id"]), u["id"]
    c = _api_client(api_app)

    r = _login(c, "alice", OP_PW)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token"].startswith("fks_")
    assert body["user"]["id"] == u["id"]
    sess = sessions.validate_session(body["token"], touch=False)
    assert sess is not None and SES_ID_RE.fullmatch(sess["id"]), sess
    assert sess["user_id"] == u["id"]

    _enrol_totp(api_app, "alice", OP_PW)
    r_mfa = _login(c, "alice", OP_PW)
    assert r_mfa.status_code == 200, r_mfa.text
    assert r_mfa.json()["mfa_required"] is True
    assert r_mfa.json()["mfa_token"].startswith("mfa_")

    raw_sa, sa = service_accounts.create_service_account("ci-bot", "operator", created_by="cli")
    assert raw_sa.startswith("fka_")
    assert SA_ID_RE.fullmatch(sa["id"]), sa["id"]
    r_me = c.get("/api/auth/me", headers=_bearer(raw_sa))
    assert r_me.status_code == 200
    assert r_me.json()["user"]["id"] == sa["id"]


# ---------------------------------------------------------------------------
# 2. Lockout and what a good sign-in clears
# ---------------------------------------------------------------------------


def test_non_admin_hard_lockout_and_good_password_clears_failures(api_app):
    """A non-admin account locks after lock_max wrong passwords whatever address they came from; a good
    password-only sign-in clears the failures first."""
    pol = _enable_policy()
    pol["password"]["lock_max"] = 5
    pol["password"]["lock_window_s"] = 600
    policy.save_policy(pol)
    users.create_user("op_lock", "operator", password=OP_PW)
    users.create_user("op_plain", "operator", password=OP_PW)

    # Five wrong passwords lock the account; the right one is then refused with the same answer.
    c1 = _api_client(api_app, "10.0.0.10")
    for _ in range(5):
        r_bad = _login(c1, "op_lock", "wrong-pass-0")
        assert r_bad.status_code == 401
        assert r_bad.json()["error"] == "invalid_credentials"
        assert _last_failure_reason() == "bad_password"
    r_locked = _login(c1, "op_lock", OP_PW)
    assert r_locked.status_code == 401
    assert r_locked.json()["error"] == "invalid_credentials"
    assert _last_failure_reason() == "locked"
    # Another address is refused as well: a non-admin lock belongs to the account.
    r_other = _login(_api_client(api_app, "10.0.0.11"), "op_lock", OP_PW)
    assert r_other.status_code == 401
    assert _last_failure_reason() == "locked"

    # Three wrong passwords and a good one clear the failures: five fresh wrong tries are allowed before the lock.
    c2 = _api_client(api_app, "10.0.0.20")
    for _ in range(3):
        assert _login(c2, "op_plain", "wrong-pass-1").status_code == 401
    assert _login(c2, "op_plain", OP_PW).status_code == 200
    for _ in range(5):
        assert _login(c2, "op_plain", "wrong-pass-2").status_code == 401
        assert _last_failure_reason() == "bad_password"
    assert _login(c2, "op_plain", OP_PW).status_code == 401
    assert _last_failure_reason() == "locked"


def test_good_password_with_mfa_keeps_prior_failures(api_app, monkeypatch):
    """With a second factor enrolled a good password refunds only its own slot: earlier failures still count."""
    _wire_helper(monkeypatch, _real_helper_call)
    pol = _enable_policy()
    pol["password"]["lock_max"] = 5
    policy.save_policy(pol)
    users.create_user("op_mfa", "operator", password=OP_PW)
    _enrol_totp(api_app, "op_mfa", OP_PW)

    c = _api_client(api_app, "10.0.0.21")
    for _ in range(4):
        assert _login(c, "op_mfa", "wrong-pass-3").status_code == 401
    r_good = _login(c, "op_mfa", OP_PW)
    assert r_good.status_code == 200, r_good.text
    assert r_good.json()["mfa_required"] is True and "token" not in r_good.json()

    # One more failure fills lock_max=5 and locks the next attempt.
    assert _login(c, "op_mfa", "wrong-pass-4").status_code == 401
    assert _last_failure_reason() == "bad_password"
    assert _login(c, "op_mfa", OP_PW).status_code == 401
    assert _last_failure_reason() == "locked"


def test_admin_failures_delay_only_their_own_address(api_app):
    """Administrators back off per address without hard-locking other networks."""
    pol = _enable_policy()
    pol["password"]["lock_max"] = 3
    policy.save_policy(pol)
    users.create_user("boss", "administrator", password=ADMIN_PW)

    # Three failures from one address delay that address, even for the right password.
    c_a = _api_client(api_app, "10.1.0.5")
    for _ in range(3):
        assert _login(c_a, "boss", "wrong-pass-5").status_code == 401
        assert _last_failure_reason() == "bad_password"
    r_wait = _login(c_a, "boss", ADMIN_PW)
    assert r_wait.status_code == 401
    assert r_wait.json()["error"] == "invalid_credentials"
    assert _last_failure_reason() == "locked"

    # A different network is never locked out by the first address's failures.
    r_other = _login(_api_client(api_app, "10.2.0.9"), "boss", ADMIN_PW)
    assert r_other.status_code == 200, r_other.text
    assert r_other.json()["role"] == "administrator"


# ---------------------------------------------------------------------------
# 3. Single-use semantics (MFA challenges, enrolment and recovery codes, PKCE codes)
# ---------------------------------------------------------------------------


def test_enrol_code_recovery_codes_and_mfa_challenge_are_single_use(api_app, monkeypatch):
    """Enrolment codes, recovery codes and MFA challenge tokens are single-use and format-normalised; a wrong
    enrolment code does not spend the live one; a wrong code leaves a challenge usable."""
    _enable_policy(mfa_enabled=True)
    _wire_helper(monkeypatch, _real_helper_call)
    u = users.create_user("enr_u", "operator", password=OP_PW)
    c = _api_client(api_app, "10.0.0.30")
    tok = _login(c, "enr_u", OP_PW).json()["token"]

    # A wrong enrolment code is refused and leaves the live one unspent.
    code, _ = root_mfa.issue_enrol_code(u["id"])
    r_wrong = c.post("/api/auth/mfa/enroll", headers=_bearer(tok), json={"enrol_code": "0000-0000-0000-0000"})
    assert r_wrong.status_code == 403
    # Lowercase without dashes succeeds once, then cannot be reused.
    r_ok = c.post("/api/auth/mfa/enroll", headers=_bearer(tok), json={"enrol_code": code.lower().replace("-", "")})
    assert r_ok.status_code == 200, r_ok.text
    secret, recovery = r_ok.json()["secret"], r_ok.json()["recovery_codes"]
    assert len(recovery) == 10
    r_again = c.post("/api/auth/mfa/enroll", headers=_bearer(tok), json={"enrol_code": code})
    assert r_again.status_code == 403
    r_cf = c.post("/api/auth/mfa/confirm", headers=_bearer(tok), json={"code": mfa.totp_code(secret)})
    assert r_cf.status_code == 200, r_cf.text

    # An invalid recovery code leaves the challenge usable; a valid one (normalised) spends the challenge.
    ch1 = _login(c, "enr_u", OP_PW).json()["mfa_token"]
    r_bad = c.post("/api/auth/mfa/verify", json={"mfa_token": ch1, "recovery_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ"})
    assert r_bad.status_code == 401
    assert r_bad.json()["error"] == "invalid_mfa_code"
    r_good = c.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": ch1, "recovery_code": recovery[0].lower().replace("-", "")},
    )
    assert r_good.status_code == 200, r_good.text
    assert r_good.json()["token"].startswith("fks_")
    r_spent = c.post("/api/auth/mfa/verify", json={"mfa_token": ch1, "recovery_code": recovery[1]})
    assert r_spent.status_code == 401
    assert r_spent.json()["error"] == "invalid_mfa_token"

    # A spent recovery code never works again; the account's other recovery codes still do.
    ch2 = _login(c, "enr_u", OP_PW).json()["mfa_token"]
    r_replay = c.post("/api/auth/mfa/verify", json={"mfa_token": ch2, "recovery_code": recovery[0]})
    assert r_replay.status_code == 401
    assert r_replay.json()["error"] == "invalid_mfa_code"
    r_other = c.post("/api/auth/mfa/verify", json={"mfa_token": ch2, "recovery_code": recovery[1]})
    assert r_other.status_code == 200, r_other.text


def test_pkce_code_single_use_even_after_wrong_verifier(api_app):
    """A PKCE code trades for a token exactly once, and a wrong verifier burns it."""
    _enable_policy()
    users.create_user("pkce_u", "operator", password=OP_PW)
    verifier, challenge = _pkce_pair("v" * 48)
    hub = _hub_client()
    assert hub.post("/auth/login", headers=ORIGIN, json={"username": "pkce_u", "password": OP_PW}).status_code == 200
    c_api = _api_client(api_app)

    # Happy path exchanges once; the second use fails.
    code1 = _mint_pkce_code(hub, challenge)
    r_ok = c_api.post("/api/auth/exchange", json={"code": code1, "code_verifier": verifier, "redirect_uri": REDIR})
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["token"].startswith("fks_")
    sess = sessions.validate_session(r_ok.json()["token"], touch=False)
    assert sess is not None and SES_ID_RE.fullmatch(sess["id"]) and sess["kind"] == "client"
    r_reuse = c_api.post("/api/auth/exchange", json={"code": code1, "code_verifier": verifier, "redirect_uri": REDIR})
    assert r_reuse.status_code == 401
    assert r_reuse.json()["error"] == "invalid_code"

    # A wrong verifier consumes the code, so a retry with the right verifier fails too.
    code2 = _mint_pkce_code(hub, challenge)
    r_wrong = c_api.post("/api/auth/exchange", json={"code": code2, "code_verifier": "wrong-" + "x" * 44,
                                                      "redirect_uri": REDIR})
    assert r_wrong.status_code == 401
    assert r_wrong.json()["error"] == "invalid_code"
    r_retry = c_api.post("/api/auth/exchange", json={"code": code2, "code_verifier": verifier, "redirect_uri": REDIR})
    assert r_retry.status_code == 401
    assert r_retry.json()["error"] == "invalid_code"


# ---------------------------------------------------------------------------
# 4. Session cap, revocation on disable, service-account boundaries
# ---------------------------------------------------------------------------


def test_session_cap_evicts_oldest_and_disabling_ends_sessions():
    """The per-user session cap evicts the oldest session; disabling the user ends the rest at once."""
    pol = _enable_policy()
    pol["sessions"]["max_sessions_per_user"] = 3
    policy.save_policy(pol)
    u = users.create_user("cap_u", "operator", password=OP_PW)

    consoles = []
    for _ in range(4):
        hub = _hub_client()
        r = hub.post("/auth/login", headers=ORIGIN, json={"username": "cap_u", "password": OP_PW})
        assert r.status_code == 200, r.text
        consoles.append(hub)

    # Oldest evicted, newest 3 kept.
    assert [h.get("/auth/me").json()["authenticated"] for h in consoles] == [False, True, True, True]
    assert len(sessions.list_sessions(u["id"])) == 3

    # Disabling the user invalidates the remaining sessions and records the revocation.
    users.update_user(u["id"], active=False)
    assert [h.get("/auth/me").json()["authenticated"] for h in consoles[1:]] == [False, False, False]
    assert sessions.sessions_revoked_at(u["id"]) > 0.0


def test_service_account_cidr_owner_and_revoke_boundaries(api_app):
    """Service accounts enforce allowed_cidrs, the owner's role and the active flag on the kit API."""
    _enable_policy()
    owner = users.create_user("sa_owner", "operator", password=OP_PW)
    raw_tok, sa = service_accounts.create_service_account(
        "deploy-bot",
        "operator",
        expires_in_days=30,
        allowed_cidrs=["10.20.0.0/16"],
        created_by=owner["username"],
        owner_id=owner["id"],
    )
    inside = _api_client(api_app, "10.20.5.4")
    outside = _api_client(api_app, "192.168.1.5")

    # An allowed address succeeds; an address outside the CIDR is refused.
    r_in = inside.get("/api/auth/me", headers=_bearer(raw_tok))
    assert r_in.status_code == 200
    assert r_in.json()["user"]["id"] == sa["id"] and r_in.json()["role"] == "operator"
    assert outside.get("/api/auth/me", headers=_bearer(raw_tok)).status_code == 401

    # Demoting the owner below the service account's role invalidates the token; promoting restores it.
    users.update_user(owner["id"], role="viewer")
    assert inside.get("/api/auth/me", headers=_bearer(raw_tok)).status_code == 401
    users.update_user(owner["id"], role="operator")
    assert inside.get("/api/auth/me", headers=_bearer(raw_tok)).status_code == 200

    # An explicit revoke ends it for good.
    assert service_accounts.revoke_service_account(sa["id"]) is True
    assert inside.get("/api/auth/me", headers=_bearer(raw_tok)).status_code == 401


# ---------------------------------------------------------------------------
# 5. Event store hash chain, audit isolation, conditions, carry & dedup
# ---------------------------------------------------------------------------


def test_event_store_security_hash_chain_interleaved_and_audit_isolation():
    """Security events form an uninterrupted SHA-256 chain from ZERO_HASH and are hidden without audit permission."""
    store = events.store()
    assert store.chain_head() == {"id": 0, "hash": events.ZERO_HASH}

    ts = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    e1 = store.write(
        "auth.login",
        {"type": "hub", "id": "alice"},
        {"type": "user", "id": "usr_0123456789abcdef", "name": "alice"},
        {"method": "local", "ip": "127.0.0.1", "surface": "api"},
        now=ts,
    )
    # Interleaved non-security event carries no hashes and does not advance chain_head.
    e_nonsec = store.write(
        "hub.started",
        {"type": "hub", "id": "hub"},
        {"type": "hub"},
        {"version": "1.0.0"},
        now=ts,
    )
    e2 = store.write(
        "auth.login_failed",
        {"type": "hub", "id": "alice"},
        {"type": "hub"},
        {"username": "alice", "method": "local", "ip": "127.0.0.1", "reason": "bad_password"},
        now=ts,
    )

    assert e1["id"] == 1 and e_nonsec["id"] == 2 and e2["id"] == 3
    assert event_kinds.is_security("auth.login") is True
    assert event_kinds.is_security("hub.started") is False
    assert "entry_hash" not in e_nonsec and "prev_hash" not in e_nonsec

    assert e1["prev_hash"] == events.ZERO_HASH
    assert HEX64_RE.fullmatch(e1["entry_hash"])
    assert e1["entry_hash"] == events.chain_hash(e1["prev_hash"], events.chain_payload(e1))

    assert e2["prev_hash"] == e1["entry_hash"]
    assert HEX64_RE.fullmatch(e2["entry_hash"])
    assert e2["entry_hash"] == events.chain_hash(e2["prev_hash"], events.chain_payload(e2))
    assert store.chain_head() == {"id": e2["id"], "hash": e2["entry_hash"]}

    # Audit read isolation (F-076): without audit decision, security events are omitted.
    unauth = store.read(since=0)
    assert [e["kind"] for e in unauth["events"]] == ["hub.started"]
    assert store.get(e1["id"]) is None
    assert store.get(e_nonsec["id"]) is not None

    # With administrator audit decision, all events including security hashes are returned.
    admin_audit = audit_read.decide({"role": "administrator"})
    authed = store.read(since=0, audit=admin_audit)
    assert [e["id"] for e in authed["events"]] == [1, 2, 3]
    assert store.get(e2["id"], audit=admin_audit)["entry_hash"] == e2["entry_hash"]


def test_event_store_conditions_carry_and_write_many_dedup():
    """Conditions use 'raised'/'cleared', carry() advances the file store's high-water IDs, and write_many
    deduplicates."""
    store = events.store()
    ts = datetime(2026, 11, 29, 12, 10, 0, tzinfo=timezone.utc)

    raised = store.write(
        "check.failed",
        {"type": "hub", "id": "char-check"},
        {"type": "hub"},
        {"text": "check failed"},
        now=ts,
    )
    assert raised["condition"] == {"key": "check:char-check", "state": "raised"}
    assert store.is_raised("check:char-check") is True

    cleared = store.write(
        "check.ok",
        {"type": "hub", "id": "char-check"},
        {"type": "hub"},
        {"text": "check recovered"},
        now=ts,
    )
    assert cleared["condition"] == {"key": "check:char-check", "state": "cleared"}
    assert store.is_raised("check:char-check") is False

    # write_many deduplicates identical events sent twice.
    item = {
        "kind": "hub.started",
        "subject": {"type": "hub", "id": "hub"},
        "actor": {"type": "hub"},
        "data": {"version": "1.0.0"},
        "now": ts,
    }
    first_ids = store.write_many([item])
    second_ids = store.write_many([item])
    assert first_ids == second_ids

    # Storage design section 3.4: carry() is a file-store operation. The file store moves its high-water mark so
    # its ids continue strictly above it; the PostgreSQL store takes its ids from audit.chain_head, so a carried
    # id raises the file store's mark (the ids after a disable) and leaves the database's sequence as it was.
    if isinstance(store, events.PgEventStore):
        before = store.last_id()
        store.carry(500)
        after = store.write("hub.started", {"type": "hub", "id": "hub"}, {"type": "hub"}, {"version": "1.0.1"}, now=ts)
        assert after["id"] == before + 1
        assert store.last_id() == after["id"]
        assert events.EventStore().last_id() >= 500
    else:
        store.carry(500)
        after = store.write("hub.started", {"type": "hub", "id": "hub"}, {"type": "hub"}, {"version": "1.0.1"}, now=ts)
        assert after["id"] > 500
        assert store.last_id() == after["id"]
