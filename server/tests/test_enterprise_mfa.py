"""Tests for enterprise TOTP MFA, recovery codes, enrollment, two-step login, and admin reset."""
from __future__ import annotations

import hashlib

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import config, event_sink, pairing, setup_page
from filament_kit.enterprise import mfa, policy, sessions, users
from filament_kit.enterprise.users import AuthError


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    """Isolate config/state/opt dirs, speed up scrypt, and enable the enterprise module."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})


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
# 3. Enrollment -> confirm -> verify_user_mfa -> disable_user_mfa
# ---------------------------------------------------------------------------


def test_mfa_enrollment_verify_and_disable_lifecycle():
    u = users.create_user("mfa_user", "operator", password="strong-password-123")
    uid = u["id"]

    enr = mfa.begin_enrollment(uid, "mfa_user")
    assert enr["uri"].startswith("otpauth://totp/")
    assert "mfa_user" in enr["uri"]
    assert enr["secret"] in enr["uri"]
    assert "<svg" in enr["qr_svg"]
    assert len(enr["recovery_codes"]) == 10

    rec_hashes = [
        hashlib.sha256(c.replace("-", "").upper().encode("utf-8")).hexdigest()
        for c in enr["recovery_codes"]
    ]

    # Wrong code fails confirmation
    assert mfa.confirm_enrollment(uid, enr["secret"], "000000", rec_hashes) is False
    assert users.get_user_internal(uid)["mfa_enabled"] is False

    # Valid code confirms enrollment
    code = mfa.totp_code(enr["secret"])
    assert mfa.confirm_enrollment(uid, enr["secret"], code, rec_hashes) is True
    internal = users.get_user_internal(uid)
    assert internal["mfa_enabled"] is True
    assert internal["mfa_secret_enc"].startswith("enc:v1:")

    # Same TOTP code in same step is rejected (replay protection from confirm_enrollment)
    assert mfa.verify_user_mfa(uid, code) is False

    # Recovery code works once
    rec0 = enr["recovery_codes"][0]
    assert mfa.verify_user_mfa(uid, rec0) is True
    assert mfa.verify_user_mfa(uid, rec0) is False

    # Wrong code fails
    assert mfa.verify_user_mfa(uid, "000000") is False

    # Disable clears MFA
    mfa.disable_user_mfa(uid)
    internal_after = users.get_user_internal(uid)
    assert internal_after["mfa_enabled"] is False
    assert internal_after["mfa_secret_enc"] == ""
    assert mfa.verify_user_mfa(uid, rec0) is False


# ---------------------------------------------------------------------------
# 4. Two-step login + admin reset MFA via SetupPage routes
# ---------------------------------------------------------------------------


def _make_setup_client():
    class _FakeHelper:
        def __call__(self, req: dict) -> dict:
            op = req.get("op")
            if op == "enterprise_auth_local":
                try:
                    u = users.authenticate_local(req["username"], req["password"])
                except AuthError as exc:
                    raise setup_page.Refused(401, str(exc)) from None
                return {"ok": True, "user": u}
            if op == "enterprise_auth_me":
                sess = sessions.validate_session(req["token"])
                if sess is None:
                    return {"authenticated": False, "user": None}
                return {"authenticated": True, "user": {"id": sess["user_id"], "username": sess["username"], "role": sess["role"]}}
            if op == "enterprise_mfa_reset":
                mfa.disable_user_mfa(req["user_id"])
                return {"ok": True, "user": users.get_user(req["user_id"])}
            return {"ok": True}

    page = setup_page.SetupPage(helper=_FakeHelper(), hosts=lambda: {"workshop-hub"})
    client = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    return client


def test_two_step_mfa_login_challenge_and_admin_reset_mfa():
    admin = users.create_user("mfa_admin", "administrator", password="admin-password-123")
    uid = admin["id"]

    secret = mfa.generate_totp_secret()
    _, rec_hashes = mfa.generate_recovery_codes()
    past_step = int((1_700_000_000.0) // 30)
    secret_enc = mfa.secrets_store.encrypt_secret(f"mfa:{uid}", secret)
    users.set_user_mfa(uid, True, secret_enc, rec_hashes, last_step=past_step)

    c = _make_setup_client()
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Step 1: /auth/login returns mfa_required + mfa_token (no fk_session cookie yet)
    r1 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin", "password": "admin-password-123"})
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["mfa_required"] is True
    assert body1["mfa_token"]
    assert "__Host-fk_session" not in c.cookies

    # Admin reset MFA route clears MFA for user
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    policy.save_policy(pol)
    # the administrator's own session passed its second factor (F-064: one that did not is refused)
    admin_tok, _ = sessions.create_session(admin, kind="browser", auth_method="local", mfa_satisfied=True)
    c.cookies.set("__Host-fk_session", admin_tok)
    r_reset = c.post(f"/setup/api/enterprise/users/{uid}/reset-mfa", headers=origin_hdr, json={})
    assert r_reset.status_code == 200
    assert r_reset.json()["ok"] is True
    assert users.get_user_internal(uid)["mfa_enabled"] is False


def test_two_step_mfa_verify_route():
    admin = users.create_user("mfa_admin2", "administrator", password="admin-password-123")
    uid = admin["id"]

    secret = mfa.generate_totp_secret()
    _, rec_hashes = mfa.generate_recovery_codes()
    past_step = int((1_700_000_000.0) // 30)
    secret_enc = mfa.secrets_store.encrypt_secret(f"mfa:{uid}", secret)
    users.set_user_mfa(uid, True, secret_enc, rec_hashes, last_step=past_step)

    c = _make_setup_client()
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    r1 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin2", "password": "admin-password-123"})
    mfa_token1 = r1.json()["mfa_token"]

    # Wrong MFA code emits auth.mfa_failed and returns 401
    class _CaptureSink(event_sink.NullSink):
        def __init__(self):
            self.events: list[dict] = []

        def write(self, kind, subject, actor=None, data=None, **kw):
            ev = {"kind": kind, "subject": subject, "actor": actor, "data": data or {}}
            self.events.append(ev)
            return ev

    sink = _CaptureSink()
    prev_sink = event_sink.sink()
    event_sink.set_sink(sink)
    try:
        r_bad = c.post(
            "/auth/mfa/verify",
            headers=origin_hdr,
            json={"mfa_token": mfa_token1, "code": "000000"},
        )
    finally:
        event_sink.set_sink(prev_sink)
    assert r_bad.status_code == 401
    assert any(ev["kind"] == "auth.mfa_failed" for ev in sink.events)

    # Re-issue challenge and verify with valid TOTP -> fk_session cookie
    r2 = c.post("/auth/login", headers=origin_hdr, json={"username": "mfa_admin2", "password": "admin-password-123"})
    mfa_token2 = r2.json()["mfa_token"]
    valid_code = mfa.totp_code(secret)
    r_ok = c.post(
        "/auth/mfa/verify",
        headers=origin_hdr,
        json={"mfa_token": mfa_token2, "code": valid_code},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert "__Host-fk_session" in c.cookies
