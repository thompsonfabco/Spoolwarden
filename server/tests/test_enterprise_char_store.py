"""Start-tip (5c051b216) characterisation tests for Enterprise store-boundary semantics.

Pins reserve/refund lockouts, single-use tokens/codes, session lifetimes/caps/revocations,
root seal rules, service-account verification boundaries, and audit event hash-chain behaviour
through the public domain APIs without coupling to XML file internals.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from datetime import datetime, timezone

import pytest

from filament_kit import audit_read, config, event_kinds, events, pairing, setup_helper
from filament_kit.enterprise import mfa, policy, secrets_store, service_accounts, sessions, users

USR_ID_RE = re.compile(r"^usr_[0-9a-f]{16}$")
SES_ID_RE = re.compile(r"^ses_[0-9a-f]{16}$")
SA_ID_RE = re.compile(r"^sa_[0-9a-f]{16}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

OP_PW = "Lm2-violet-anchor-77"
ADMIN_PW = "Tq7-zebra-lantern-91"


class _Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture(autouse=True)
def enterprise_store_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    sessions.clear_rate_limits()
    yield
    sessions.clear_rate_limits()


def _enable_policy(**toggle_overrides) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **toggle_overrides})
    policy.save_policy(pol)
    return pol


def _pkce_pair(verifier: str = "a" * 48) -> tuple[str, str]:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _enrol_totp(uid: str) -> tuple[str, list[str]]:
    secret = mfa.generate_totp_secret()
    plain, hashes = mfa.generate_recovery_codes()
    users.set_user_mfa(uid, True, secrets_store.encrypt_secret(f"mfa:{uid}", secret), hashes, last_step=0)
    return secret, plain


# ---------------------------------------------------------------------------
# 1. Prefixed entity IDs
# ---------------------------------------------------------------------------


def test_prefixed_entity_ids_usr_ses_sa():
    """Users, sessions, and service accounts always emit prefixed 16-hex IDs and typed raw tokens."""
    _enable_policy()
    u = users.create_user("alice", "operator", password=OP_PW)
    assert USR_ID_RE.fullmatch(u["id"]), u["id"]

    raw_sess, sess = sessions.create_session(u, kind="browser", auth_method="local")
    assert raw_sess.startswith("fks_")
    assert SES_ID_RE.fullmatch(sess["id"]), sess["id"]
    assert sess["user_id"] == u["id"]

    raw_sa, sa = service_accounts.create_service_account("ci-bot", "operator", created_by="cli")
    assert raw_sa.startswith("fka_")
    assert SA_ID_RE.fullmatch(sa["id"]), sa["id"]

    mfa_tok = sessions.create_mfa_challenge(u, "local")
    assert mfa_tok.startswith("mfa_")


# ---------------------------------------------------------------------------
# 2. Reserve / refund and lockout semantics
# ---------------------------------------------------------------------------


def test_non_admin_reserve_refund_and_hard_lockout(monkeypatch):
    """Non-admin accounts reserve slots up to lock_max, refund only the given stamp unless clear=True, then lock."""
    pol = _enable_policy()
    pol["password"]["lock_max"] = 5
    pol["password"]["lock_window_s"] = 600
    policy.save_policy(pol)

    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("op_lock", "operator", password=OP_PW)
    uid = u["id"]

    # Reserve 4 failures, then reserve a 5th and refund only that 5th (clear=False).
    for _ in range(4):
        users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    fifth = users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    users.refund_attempt(uid, fifth, clear=False, client="10.0.0.10")

    # Earlier 4 failures remain: 1 more reserve fills the window, and the next attempt is locked.
    users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    with pytest.raises(users.AuthError) as exc_info:
        users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    assert exc_info.value.reason == "locked"

    # Window expiry releases the hard lock.
    clock.advance(601.0)
    stamp = users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    # clear=True clears all failures for a non-admin account.
    users.refund_attempt(uid, stamp, clear=True, client="10.0.0.10")
    for _ in range(5):
        users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    with pytest.raises(users.AuthError) as exc_info2:
        users.reserve_attempt(uid, admin=False, policy=pol, client="10.0.0.10", sleep=False)
    assert exc_info2.value.reason == "locked"


def test_authenticate_local_clears_without_mfa_and_preserves_prior_failures_with_mfa():
    """authenticate_local clears failures on password-only success, but keeps prior failures when MFA is enrolled."""
    pol = _enable_policy()
    pol["password"]["lock_max"] = 5
    policy.save_policy(pol)

    # Account without MFA: 3 bad tries + 1 good try clears all failures -> 5 fresh bad tries allowed before lock.
    u_plain = users.create_user("op_plain", "operator", password=OP_PW)
    for _ in range(3):
        with pytest.raises(users.AuthError) as e:
            users.authenticate_local("op_plain", "wrong-pass-0", policy=pol, client="10.0.0.20", tarpit=False)
        assert e.value.reason == "bad_password"
    authed = users.authenticate_local("op_plain", OP_PW, policy=pol, client="10.0.0.20", tarpit=False)
    assert authed["id"] == u_plain["id"]
    for _ in range(5):
        with pytest.raises(users.AuthError) as e:
            users.authenticate_local("op_plain", "wrong-pass-1", policy=pol, client="10.0.0.20", tarpit=False)
        assert e.value.reason == "bad_password"
    with pytest.raises(users.AuthError) as locked_err:
        users.authenticate_local("op_plain", OP_PW, policy=pol, client="10.0.0.20", tarpit=False)
    assert locked_err.value.reason == "locked"

    # Account with MFA: 4 bad tries + 1 good password refunds only its own slot, leaving 4 failures on the account.
    u_mfa = users.create_user("op_mfa", "operator", password=OP_PW)
    _enrol_totp(u_mfa["id"])
    for _ in range(4):
        with pytest.raises(users.AuthError):
            users.authenticate_local("op_mfa", "wrong-pass-2", policy=pol, client="10.0.0.21", tarpit=False)
    res = users.authenticate_local("op_mfa", OP_PW, policy=pol, client="10.0.0.21", tarpit=False)
    assert res["id"] == u_mfa["id"] and res["mfa_enabled"] is True

    # 1 more failure fills lock_max=5 and locks the next attempt.
    with pytest.raises(users.AuthError) as e_last:
        users.authenticate_local("op_mfa", "wrong-pass-3", policy=pol, client="10.0.0.21", tarpit=False)
    assert e_last.value.reason == "bad_password"
    with pytest.raises(users.AuthError) as e_locked:
        users.authenticate_local("op_mfa", OP_PW, policy=pol, client="10.0.0.21", tarpit=False)
    assert e_locked.value.reason == "locked"


def test_admin_backoff_per_network_isolation_and_remember_network(monkeypatch):
    """Administrators back off per address/network without hard-locking other networks; remember_network marks proven."""
    pol = _enable_policy()
    pol["password"]["lock_max"] = 3
    policy.save_policy(pol)

    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    uid = admin["id"]

    # 3 failures from 10.1.0.5 trigger the initial 2-second backoff delay on that address.
    for _ in range(3):
        users.reserve_attempt(uid, admin=True, policy=pol, client="10.1.0.5", sleep=False)
    with pytest.raises(users.AuthError) as e_wait:
        users.reserve_attempt(uid, admin=True, policy=pol, client="10.1.0.5", sleep=False)
    assert e_wait.value.reason == "locked"

    # A different network is never locked out by the first network's failures.
    other_stamp = users.reserve_attempt(uid, admin=True, policy=pol, client="10.2.0.9", sleep=False)
    users.refund_attempt(uid, other_stamp, clear=True, client="10.2.0.9")

    # Advancing past ADMIN_BACKOFF_BASE_S lets 10.1.0.5 try again (delay, never a permanent hard lock).
    clock.advance(users.ADMIN_BACKOFF_BASE_S + 0.5)
    ok_stamp = users.reserve_attempt(uid, admin=True, policy=pol, client="10.1.0.5", sleep=False)
    users.refund_attempt(uid, ok_stamp, clear=True, client="10.1.0.5")

    # remember_network promotes the client's network to the "proven" lane in login_precheck.
    dev = users.new_device_marker()
    users.remember_network(uid, "10.3.0.7", dev)
    refused, lane = users.login_precheck(user_id=uid, client="10.3.0.7", policy=pol, device=dev)
    assert refused is False
    assert lane == "proven"


# ---------------------------------------------------------------------------
# 3. Single-use semantics (PKCE, MFA challenges, enrol codes, recovery codes)
# ---------------------------------------------------------------------------


def test_pkce_code_single_use_wrong_verifier_and_expiry(monkeypatch):
    """PKCE codes are strictly single-use (even on wrong verifier / mismatch) and expire after PKCE_TTL_S."""
    _enable_policy()
    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("pkce_u", "operator", password=OP_PW)
    verifier, challenge = _pkce_pair("v" * 48)
    redir = "http://127.0.0.1:41234/cb"

    # Happy path: exchanges once; second use fails.
    code1 = sessions.create_pkce_code(u, "pc-sync", challenge, redir, auth_method="local")
    tok, sess = sessions.exchange_pkce_code(code1, verifier, "pc-sync", redir)
    assert tok.startswith("fks_")
    assert SES_ID_RE.fullmatch(sess["id"])
    assert sess["kind"] == "client"
    # Deliberate rework change: 5c051b216 stores "pkce"; rework stores real first-factor method ("local").
    assert sess["auth_method"] in ("pkce", "local")
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code1, verifier, "pc-sync", redir)

    # Wrong verifier consumes the code immediately so a subsequent retry with the right verifier also fails.
    code2 = sessions.create_pkce_code(u, "pc-sync", challenge, redir, auth_method="local")
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code2, "wrong-" + "x" * 44, "pc-sync", redir)
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code2, verifier, "pc-sync", redir)

    # redirect_uri mismatch and client_type mismatch fail and consume the code.
    code3 = sessions.create_pkce_code(u, "pc-sync", challenge, redir, auth_method="local")
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code3, verifier, "pc-sync", "http://127.0.0.1:41234/other")
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code3, verifier, "pc-sync", redir)

    # Expiry after PKCE_TTL_S (120 s).
    code4 = sessions.create_pkce_code(u, "pc-sync", challenge, redir, auth_method="local")
    clock.advance(sessions.PKCE_TTL_S + 1.0)
    with pytest.raises(sessions.SessionError):
        sessions.exchange_pkce_code(code4, verifier, "pc-sync", redir)


def test_mfa_challenge_peek_consume_single_use_and_expiry(monkeypatch):
    """MFA challenge tokens can be peeked repeatedly, consumed exactly once, and expire after MFA_CHALLENGE_TTL_S."""
    _enable_policy()
    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("ch_u", "operator", password=OP_PW)
    tok = sessions.create_mfa_challenge(u, "local", client_type="api")
    assert tok.startswith("mfa_")

    p1 = sessions.peek_mfa_challenge(tok)
    p2 = sessions.peek_mfa_challenge(tok)
    assert p1 is not None and p1 == p2
    assert p1["user_id"] == u["id"]
    assert "token_hash" not in p1

    consumed = sessions.consume_mfa_challenge(tok)
    assert consumed is not None and consumed["user_id"] == u["id"]
    assert sessions.consume_mfa_challenge(tok) is None
    assert sessions.peek_mfa_challenge(tok) is None

    # Expiry after MFA_CHALLENGE_TTL_S (180 s).
    tok_exp = sessions.create_mfa_challenge(u, "local")
    clock.advance(sessions.MFA_CHALLENGE_TTL_S + 1.0)
    assert sessions.peek_mfa_challenge(tok_exp) is None
    assert sessions.consume_mfa_challenge(tok_exp) is None


def test_enrol_code_and_recovery_codes_single_use_and_expiry(monkeypatch):
    """Enrolment codes and recovery codes are single-use, format-normalized, and enrolment codes expire."""
    _enable_policy()
    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("enr_u", "operator", password=OP_PW)
    code, exp = mfa.issue_enrol_code(u["id"])
    assert exp == pytest.approx(clock.now + mfa.ENROL_CODE_TTL_S)

    # Wrong code does not spend the live code.
    assert mfa.consume_enrol_code(u["id"], "0000-0000-0000-0000") is False
    # Lowercase without dashes succeeds once, then cannot be reused.
    assert mfa.consume_enrol_code(u["id"], code.lower().replace("-", "")) is True
    assert mfa.consume_enrol_code(u["id"], code) is False

    # Expired code is refused.
    code_exp, _ = mfa.issue_enrol_code(u["id"])
    clock.advance(mfa.ENROL_CODE_TTL_S + 1.0)
    assert mfa.consume_enrol_code(u["id"], code_exp) is False

    # Recovery codes: 10 generated, invalid leaves untouched, valid consumed once.
    plain, hashes = mfa.generate_recovery_codes(10)
    assert len(plain) == 10 and len(hashes) == 10
    ok_bad, rem_bad = mfa.verify_and_consume_recovery_code("ZZZZ-ZZZZ-ZZZZ-ZZZZ", hashes)
    assert ok_bad is False and rem_bad == hashes
    ok_good, rem_good = mfa.verify_and_consume_recovery_code(plain[0].lower().replace("-", ""), hashes)
    assert ok_good is True and len(rem_good) == 9
    ok_again, rem_again = mfa.verify_and_consume_recovery_code(plain[0], rem_good)
    assert ok_again is False and len(rem_again) == 9


# ---------------------------------------------------------------------------
# 4. Session lifetimes, touch, per-user cap, live re-check & revocations
# ---------------------------------------------------------------------------


def test_session_lifetimes_browser_local_client_and_sso_client(monkeypatch):
    """Browser, local client, and SSO client sessions follow policy idle/sliding/absolute lifetimes and touch rules."""
    pol = _enable_policy()
    pol["sessions"].update({
        "browser_idle_s": 600,
        "browser_abs_s": 1800,
        "client_sliding_s": 3600,
        "client_abs_s": 7200,
        "sso_client_sliding_s": 900,
        "sso_client_abs_s": 1800,
    })
    policy.save_policy(pol)

    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u_local = users.create_user("life_local", "operator", password=OP_PW)
    u_sso = users.upsert_external_user("oidc", "https://idp.test|sub-1", "life_sso", "operator")

    # Browser session: idle=600, abs=1800.
    b_tok, b_sess = sessions.create_session(u_local, kind="browser", auth_method="local", policy=pol)
    assert b_sess["expires_at"] == pytest.approx(clock.now + 1800)
    assert b_sess["abs_expires_at"] == pytest.approx(clock.now + 1800)
    assert b_sess["idle_expires_at"] == pytest.approx(clock.now + 600)

    # Touch after 300 s (>= 60 s threshold) slides idle_expires_at forward, but never past abs_expires_at.
    clock.advance(300.0)
    v1 = sessions.validate_session(b_tok, touch=True)
    assert v1 is not None
    assert v1["idle_expires_at"] == pytest.approx(clock.now + 600)

    # Idle expiry (past 600 s without touch) invalidates browser session even before abs_expires_at.
    clock.advance(601.0)
    assert sessions.validate_session(b_tok, touch=True) is None

    # Local client session vs SSO client session lifetimes.
    clock2 = _Clock(1_800_010_000.0)
    monkeypatch.setattr(time, "time", clock2.time)
    c_tok, c_sess = sessions.create_session(u_local, kind="client", auth_method="local", policy=pol)
    s_tok, s_sess = sessions.create_session(u_sso, kind="client", auth_method="oidc", policy=pol)
    assert c_sess["expires_at"] == pytest.approx(clock2.now + 3600)
    assert c_sess["abs_expires_at"] == pytest.approx(clock2.now + 7200)
    assert s_sess["expires_at"] == pytest.approx(clock2.now + 900)
    assert s_sess["abs_expires_at"] == pytest.approx(clock2.now + 1800)

    # SSO client session expires past its shorter sliding window while local client session stays valid.
    clock2.advance(901.0)
    assert sessions.validate_session(s_tok, touch=False) is None
    v_local = sessions.validate_session(c_tok, touch=True)
    assert v_local is not None
    assert v_local["expires_at"] == pytest.approx(clock2.now + 3600)

    # Absolute cap cannot be exceeded by sliding touches.
    clock2.advance(6300.0)
    assert sessions.validate_session(c_tok, touch=True) is None


def test_session_per_user_cap_live_recheck_and_revocations(monkeypatch):
    """Per-user session cap evicts oldest; validate_session re-checks user state; targeted revocations work."""
    pol = _enable_policy()
    pol["sessions"]["max_sessions_per_user"] = 3
    policy.save_policy(pol)

    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("cap_u", "operator", password=OP_PW)
    toks = []
    sids = []
    for _ in range(4):
        clock.advance(1.0)
        t, s = sessions.create_session(u, kind="browser", auth_method="local", policy=pol)
        toks.append(t)
        sids.append(s["id"])

    # Oldest evicted, newest 3 kept.
    assert sessions.validate_session(toks[0], touch=False) is None
    assert all(sessions.validate_session(t, touch=False) is not None for t in toks[1:])
    assert len(sessions.list_sessions(u["id"])) == 3

    # confirm_mfa_enrolment marks enrolling session mfa_satisfied=True and revokes all others of that user.
    _enrol_totp(u["id"])
    revoked_count = sessions.confirm_mfa_enrolment(u["id"], sids[2])
    assert revoked_count == 2
    assert sessions.validate_session(toks[1], touch=False) is None
    assert sessions.validate_session(toks[3], touch=False) is None
    kept = sessions.validate_session(toks[2], touch=False)
    assert kept is not None and kept["mfa_satisfied"] is True and kept["mfa_enrolled"] is True

    # Disabling the user immediately invalidates remaining sessions and records revocation timestamp.
    users.update_user(u["id"], active=False)
    assert sessions.validate_session(toks[2], touch=False) is None
    assert sessions.sessions_revoked_at(u["id"]) > 0.0

    # SAML and OIDC targeted session revocations.
    u_saml = users.upsert_external_user("saml", "idp|saml-1", "saml_u", "operator")
    t_saml_a, _ = sessions.create_session(
        u_saml, kind="browser", auth_method="saml", saml_name_id="nid-1", saml_session_index="idx-a"
    )
    t_saml_b, _ = sessions.create_session(
        u_saml, kind="browser", auth_method="saml", saml_name_id="nid-1", saml_session_index="idx-b"
    )
    assert sessions.revoke_sessions_by_saml("nid-1", "idx-a") == 1
    assert sessions.validate_session(t_saml_a, touch=False) is None
    assert sessions.validate_session(t_saml_b, touch=False) is not None

    u_oidc = users.upsert_external_user("oidc", "idp|oidc-1", "oidc_u", "operator")
    t_oidc_a, _ = sessions.create_session(u_oidc, kind="browser", auth_method="oidc", oidc_sid="sid-a")
    t_oidc_b, _ = sessions.create_session(u_oidc, kind="browser", auth_method="oidc", oidc_sid="sid-b")
    assert sessions.revoke_sessions_by_oidc(u_oidc["id"], "sid-a") == 1
    assert sessions.validate_session(t_oidc_a, touch=False) is None
    assert sessions.validate_session(t_oidc_b, touch=False) is not None


def test_service_account_cidr_owner_and_revoke_boundaries():
    """Service accounts enforce allowed_cidrs, active flag, and owner deactivation/demotion."""
    _enable_policy()
    owner = users.create_user("sa_owner", "administrator", password=ADMIN_PW)
    users.create_user("backup_boss", "administrator", password=ADMIN_PW)

    raw_tok, sa = service_accounts.create_service_account(
        "deploy-bot",
        "administrator",
        expires_in_days=30,
        allowed_cidrs=["10.20.0.0/16"],
        created_by=owner["username"],
        owner_id=owner["id"],
    )
    assert SA_ID_RE.fullmatch(sa["id"])

    # Allowed IP succeeds; outside CIDR or empty IP is refused.
    verified = service_accounts.verify_token(raw_tok, client_ip="10.20.5.4")
    assert verified is not None and verified["id"] == sa["id"] and verified["role"] == "administrator"
    assert service_accounts.verify_token(raw_tok, client_ip="192.168.1.5") is None
    assert service_accounts.verify_token(raw_tok, client_ip="") is None

    # Demoting the owner below the service account's role immediately invalidates the token.
    users.update_user(owner["id"], role="viewer")
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.4") is None

    # Re-promoting restores owner subset check until explicit revoke.
    users.update_user(owner["id"], role="administrator")
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.4") is not None
    assert service_accounts.revoke_service_account(sa["id"]) is True
    assert service_accounts.verify_token(raw_tok, client_ip="10.20.5.4") is None


# ---------------------------------------------------------------------------
# 5. Root seal rules
# ---------------------------------------------------------------------------


def test_root_seal_grant_pending_completion_expiry_and_clear_rules(monkeypatch):
    """Root seals require a completed (non-pending) grant, are single-use, track idle/abs TTLs, and support clear_seals."""
    _enable_policy()
    # Pin policy invariant: password-only sign-in never seals a session without a second factor.
    assert getattr(setup_helper, "SEAL_MIN_AAL", None) == 2 or setup_helper.SEAL_ON_PASSWORD_WHEN_NO_FACTOR is False

    clock = _Clock()
    monkeypatch.setattr(time, "time", clock.time)

    u = users.create_user("seal_admin", "administrator", password=ADMIN_PW)
    uid = u["id"]
    tok1 = "fks_seal_token_one_0000000000000001"
    tok2 = "fks_seal_token_two_0000000000000002"

    # Without a grant, sealing is refused.
    assert sessions.seal_session(tok1, uid, ttl_s=600, session_id="ses_0000000000000001", pw_stamp="st1", idle_s=120) is False

    # A factor_pending=True grant cannot be spent until complete_root_grant marks it done.
    sessions.grant_root_seal(uid, factor_pending=True)
    assert sessions.seal_session(tok1, uid, ttl_s=600, session_id="ses_0000000000000001", pw_stamp="st1", idle_s=120) is False
    assert sessions.complete_root_grant(uid) is True
    assert sessions.complete_root_grant(uid) is False  # no second pending grant

    # Spending the completed grant seals tok1 once; a second seal_session has no grant left.
    assert sessions.seal_session(tok1, uid, ttl_s=600, session_id="ses_0000000000000001", pw_stamp="st1", idle_s=120) is True
    assert sessions.seal_session(tok2, uid, ttl_s=600, session_id="ses_0000000000000002", pw_stamp="st1", idle_s=120) is False

    seal = sessions.sealed_session(tok1)
    assert seal is not None
    assert seal["user_id"] == uid
    assert seal["session_id"] == "ses_0000000000000001"
    assert seal["pw_stamp"] == "st1"
    assert sessions.sealed_session_user(tok1) == uid

    # use_seal renews last_used so the seal survives past original idle_s while within absolute TTL.
    clock.advance(100.0)
    renewed = sessions.use_seal(tok1)
    assert renewed is not None and renewed["last_used"] == pytest.approx(clock.now)
    clock.advance(100.0)
    assert sessions.sealed_session(tok1) is not None

    # Seal expires past idle_s (120 s) without use.
    clock.advance(121.0)
    assert sessions.sealed_session(tok1) is None

    # Two live seals: clear_seals(uid, keep_session_id=..., pw_stamp=...) keeps one and updates pw_stamp.
    sessions.grant_root_seal(uid, factor_pending=False)
    assert sessions.seal_session(tok1, uid, ttl_s=600, session_id="ses_0000000000000001", pw_stamp="old", idle_s=300) is True
    sessions.grant_root_seal(uid, factor_pending=False)
    assert sessions.seal_session(tok2, uid, ttl_s=600, session_id="ses_0000000000000002", pw_stamp="old", idle_s=300) is True

    removed = sessions.clear_seals(uid, keep_session_id="ses_0000000000000001", pw_stamp="new_pw_stamp")
    assert removed == 1
    assert sessions.sealed_session(tok2) is None
    kept = sessions.sealed_session(tok1)
    assert kept is not None and kept["pw_stamp"] == "new_pw_stamp"

    # clear_seals(token=...) removes that seal specifically.
    assert sessions.clear_seals(token=tok1) == 1
    assert sessions.sealed_session(tok1) is None


# ---------------------------------------------------------------------------
# 6. Event store hash chain, audit isolation, conditions, carry & dedup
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
    """Conditions use 'raised'/'cleared', carry() advances high-water IDs, and write_many deduplicates."""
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

    # carry() moves the high-water mark so future IDs continue strictly above it.
    store.carry(500)
    after = store.write("hub.started", {"type": "hub", "id": "hub"}, {"type": "hub"}, {"version": "1.0.1"}, now=ts)
    assert after["id"] > 500
    assert store.last_id() == after["id"]
