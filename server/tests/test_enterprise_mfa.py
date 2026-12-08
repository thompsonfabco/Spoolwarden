"""Tests for enterprise TOTP MFA, recovery codes, enrollment, two-step login, and admin reset."""
from __future__ import annotations

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import newnames
from spoolwarden import audit_read, config, events, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import mfa, policy, root_mfa, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, attach PG store, speed up scrypt, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


# ---------------------------------------------------------------------------
# 1. TOTP generation, ±1 window skew, and replay protection
# ---------------------------------------------------------------------------


def test_totp_generation_skew_and_replay_protection():
    secret = mfa.generate_totp_secret()
    assert len(secret) == 32  # 160-bit base32 without padding

    t0 = 1_700_000_000.0
    code_cur = mfa.totp_code(secret, for_time=t0)
    assert len(code_cur) == 6 and code_cur.isdigit()

    # Exact step verifies
    ok, step = mfa.verify_totp(secret, code_cur, now=t0)
    assert ok is True
    assert step == int(t0 // 30)

    # -1 and +1 window skew verify
    code_prev = mfa.totp_code(secret, for_time=t0 - 30)
    ok_prev, step_prev = mfa.verify_totp(secret, code_prev, now=t0)
    assert ok_prev is True
    assert step_prev == step - 1

    code_next = mfa.totp_code(secret, for_time=t0 + 30)
    ok_next, step_next = mfa.verify_totp(secret, code_next, now=t0)
    assert ok_next is True
    assert step_next == step + 1

    # ±2 steps are outside the skew window
    code_far_past = mfa.totp_code(secret, for_time=t0 - 60)
    assert mfa.verify_totp(secret, code_far_past, now=t0) == (False, 0)
    code_far_future = mfa.totp_code(secret, for_time=t0 + 60)
    assert mfa.verify_totp(secret, code_far_future, now=t0) == (False, 0)

    # Replay protection: step <= last_step is rejected
    assert mfa.verify_totp(secret, code_cur, last_step=step, now=t0) == (False, 0)
    assert mfa.verify_totp(secret, code_prev, last_step=step, now=t0) == (False, 0)
    # Next step still succeeds
    assert mfa.verify_totp(secret, code_next, last_step=step, now=t0) == (True, step + 1)


# ---------------------------------------------------------------------------
# 2. Recovery codes
# ---------------------------------------------------------------------------


def test_recovery_codes_generation_and_single_use():
    plain, hashes = mfa.generate_recovery_codes()
    assert len(plain) == 10
    assert len(hashes) == 10
    assert len(set(plain)) == 10

    # Invalid code rejected without consuming anything
    ok_bad, rem_bad = mfa.verify_and_consume_recovery_code("0000-0000", hashes)
    assert ok_bad is False
    assert rem_bad == hashes

    # Valid code (even lowercase without dash) succeeds and is consumed
    target = plain[3]
    ok, remaining = mfa.verify_and_consume_recovery_code(target.lower().replace("-", ""), hashes)
    assert ok is True
    assert len(remaining) == 9

    # Re-using the consumed code fails
    ok_reuse, rem_reuse = mfa.verify_and_consume_recovery_code(target, remaining)
    assert ok_reuse is False
    assert len(rem_reuse) == 9


# ---------------------------------------------------------------------------
# 3. Enrollment -> confirm -> verify -> disable lifecycle in PostgreSQL
# ---------------------------------------------------------------------------


def test_mfa_enrollment_verify_and_disable_lifecycle():
    u = users.create_user("mfa_user", "operator", password="strong-password-123")
    uid = u["id"]

    secret, rec_codes = root_mfa.begin(uid)
    assert len(secret) == 32
    assert len(rec_codes) == 10
    uri = mfa.provisioning_uri(secret, "mfa_user")
    assert uri.startswith("otpauth://totp/")
    assert "mfa_user" in uri
    assert secret in uri
    assert "<svg" in mfa.qr_svg(uri)

    # Wrong code fails confirmation
    wrong = "000000" if mfa.totp_code(secret) != "000000" else "999999"
    assert root_mfa.confirm(uid, wrong) is False
    assert root_mfa.enrolled(uid) is False

    # Valid code confirms enrollment and stores enc:v2: seed in PostgreSQL
    code = mfa.totp_code(secret)
    assert root_mfa.confirm(uid, code) is True
    assert root_mfa.enrolled(uid) is True

    st = get_store("helper")
    assert st.write is not None
    with st.write.helper() as tx:
        totp_row = cred_repos.get_totp_for_update(tx, uid)
    assert totp_row is not None
    assert totp_row[1].startswith("enc:v2:")

    # Same TOTP code in same step is rejected (replay protection from confirm)
    assert root_mfa.verify(uid, code) is False

    # Recovery code works once
    rec0 = rec_codes[0]
    assert root_mfa.verify(uid, rec0) is True
    assert root_mfa.verify(uid, rec0) is False

    # Wrong code fails
    assert root_mfa.verify(uid, "000000") is False

    # Disable clears second factors in PostgreSQL
    root_mfa.clear(uid)
    assert root_mfa.enrolled(uid) is False
    assert root_mfa.verify(uid, rec_codes[1]) is False


# ---------------------------------------------------------------------------
# 4. Two-step login + admin reset MFA via SetupPage routes
# ---------------------------------------------------------------------------


def _make_setup_client():
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )


def test_two_step_mfa_login_challenge_and_admin_reset_mfa():
    admin = users.create_user("mfa_admin", "administrator", password="admin-password-123")
    uid = admin["id"]
    enterprise_seal.enrol_totp(uid)

    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "mfa_enabled": True})
    policy.save_policy(pol)

    c = _make_setup_client()
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Step 1: /auth/login returns mfa_required + mfa_token (no fk_session cookie yet)
    r1 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin", "password": "admin-password-123"})
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["mfa_required"] is True
    assert body1["mfa_token"]
    assert newnames.SESSION_COOKIE not in c.cookies

    # Admin reset MFA route clears MFA for target user (using sealed AAL-2 admin session)
    target = users.create_user("mfa_target", "operator", password="target-password-123")
    enterprise_seal.enrol_totp(target["id"])
    assert root_mfa.enrolled(target["id"]) is True

    admin_tok, _ = enterprise_seal.seal_local_browser_session("mfa_admin", "admin-password-123")
    c.cookies.set("__Host-fk_session", admin_tok)
    r_reset = c.post(f"/setup/api/enterprise/users/{target['id']}/reset-mfa", headers=origin_hdr, json={})
    assert r_reset.status_code == 200, r_reset.text
    assert r_reset.json()["ok"] is True
    assert root_mfa.enrolled(target["id"]) is False


def test_two_step_mfa_verify_route():
    admin = users.create_user("mfa_admin2", "administrator", password="admin-password-123")
    uid = admin["id"]
    secret, codes = enterprise_seal.enrol_totp(uid)

    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "mfa_enabled": True})
    policy.save_policy(pol)

    c = _make_setup_client()
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    r1 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin2", "password": "admin-password-123"})
    assert r1.status_code == 200
    mfa_token1 = r1.json()["mfa_token"]

    # Wrong MFA code emits auth.mfa_failed and returns 401
    wrong = "000000" if mfa.totp_code(secret) != "000000" else "999999"
    r_bad = c.post(
        "/auth/mfa/verify",
        headers=origin_hdr,
        json={"mfa_token": mfa_token1, "code": wrong},
    )
    assert r_bad.status_code == 401
    # security kinds come back only to a read that is allowed them (F-076)
    admin_audit = audit_read.decide({"role": "administrator"})
    stored_kinds = {ev["kind"] for ev in events.read(limit=200, audit=admin_audit)["events"]}
    assert "auth.mfa_failed" in stored_kinds

    # Re-issue challenge and verify with unused recovery code -> __Host-fk_session cookie
    r2 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin2", "password": "admin-password-123"})
    mfa_token2 = r2.json()["mfa_token"]
    r_ok = c.post(
        "/auth/mfa/verify",
        headers=origin_hdr,
        json={"mfa_token": mfa_token2, "code": codes.pop()},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["ok"] is True
    assert newnames.SESSION_COOKIE in c.cookies
