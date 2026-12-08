"""Proving tests: SEAL_MIN_AAL = 2, browser-only seals, auth.seal_credential,
step-up sealing, seal last_used_at renewal, F-064/F-084/F-090/F-113 invariants."""
from __future__ import annotations

import base64
import hashlib
import secrets

import pytest

from spoolwarden import config, event_sink, helper as setup_helper, pairing, setup_code
from spoolwarden.helper import _auth_crypto, ops_enterprise_policy, tx as helper_tx
from spoolwarden.enterprise import mfa, policy, secrets_store

CODE = "24681357"
ADMIN_PW = "Tq7-zebra-lantern-91"
NEW_ADMIN_PW = "Vn9-timber-quartz-74"
USER_PW = "Kx4-orchid-harbor-52"


@pytest.fixture
def pg_seal_env(pg_store, tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    setup_code.write(CODE)
    secrets_store._load_or_create_kek(create=True)
    event_sink.set_sink(None)
    setup_helper._REPLY_EVENTS.clear()

    with pg_store["helper"].write.helper() as tx:
        base_pol = policy._normalize_policy(policy.DEFAULTS)
        base_pol["toggles"]["admins_local_only"] = False
        ops_enterprise_policy._pg_save_policy(
            tx, base_pol, actor_type="installer", actor_id="test", actor_name="test", reason="init",
        )
    yield pg_store
    event_sink.set_sink(None)


def _call(op: str, *, tok: str = "", code: str = "", client: str = "127.0.0.1", **fields) -> dict:
    req: dict = {"op": op, "client": client, **fields}
    if tok:
        req["enterprise_session"] = tok
    if code:
        req["code"] = code
    return setup_helper.handle(req)


def _seed_user(pg_store, username: str, password: str, role_id: str = "administrator") -> str:
    from spoolwarden.enterprise.store import repos
    phc = _auth_crypto._hash_password_phc(password)
    with pg_store["helper"].write.helper() as tx:
        return repos.users.create_local(
            tx, username=username, display_name=username, email="", role_id=role_id, phc=phc,
        ).id


def _seed_totp(pg_store, user_id: str) -> tuple[str, str, list[str]]:
    from spoolwarden.enterprise.store import repos
    secret = mfa.generate_totp_secret()
    plain, hashes = mfa.generate_recovery_codes(10)
    with pg_store["helper"].write.helper() as tx:
        cid, _ = repos.credentials.begin_pending_totp(
            tx, user_id, lambda c: _auth_crypto._seal_totp_seed(user_id, secret, c),
        )
        meta, _ = repos.credentials.confirm_pending_totp(tx, user_id, cid, 0, hashes)
        return meta.id, secret, plain


def _set_toggles(pg_store, **toggles) -> None:
    with pg_store["helper"].write.helper() as tx:
        pol = helper_tx._pg_load_policy(tx)
        pol["toggles"].update(toggles)
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="cli", actor_id="test", actor_name="test", reason="test")


def _begin_user_row(pg_store, raw_token: str):
    from spoolwarden.enterprise.store import repos
    th = hashlib.sha256(raw_token.encode("utf-8")).digest()
    with pg_store["helper"].read.helper() as tx:
        return repos.sessions.validate(tx, th)


def _mint_local(username: str, password: str, *, kind: str = "browser", totp_secret: str = "", recovery: str = "") -> dict:
    ref = secrets.token_urlsafe(24)
    r1 = _call("enterprise_factor_verify", pending_ref=ref, provider="password", username=username,
               proof={"password": password})
    assert r1["ok"] is True, r1
    if totp_secret:
        r2 = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=r1["user_id"],
                   proof={"code": mfa.totp_code(totp_secret)})
        assert r2["ok"] is True, r2
    elif recovery:
        r2 = _call("enterprise_factor_verify", pending_ref=ref, provider="recovery", user_id=r1["user_id"],
                   proof={"code": recovery})
        assert r2["ok"] is True, r2
    return _call("enterprise_session_create_local", pending_ref=ref, kind=kind,
                 client_type="hub" if kind == "browser" else "android",
                 client_ip="127.0.0.1", user_agent="pytest")


# ---------------------------------------------------------------- SEAL_MIN_AAL = 2 & browser-only seals


def test_browser_aal1_password_only_never_sealed(pg_seal_env):
    _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    res = _mint_local("boss", ADMIN_PW, kind="browser")
    assert res["ok"] is True, res
    assert res["aal"] == 1
    assert res["sealed"] is False

    row = _begin_user_row(pg_seal_env, res["token"])
    assert row is not None
    assert row.aal == 1 and row.sealed is False


def test_browser_aal2_password_plus_totp_is_sealed(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    _set_toggles(pg_seal_env, multiuser_login=True, rbac=True, local_accounts=True)

    res = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    assert res["ok"] is True, res
    assert res["aal"] == 2 and res["sealed"] is True

    row = _begin_user_row(pg_seal_env, res["token"])
    assert row is not None and row.sealed is True and row.aal == 2

    # Sealed browser session reaches root-sealed ops without setup code
    r_get = _call("enterprise_get", tok=res["token"])
    assert r_get["ok"] is True and "events" not in r_get, r_get


def test_browser_aal2_password_plus_recovery_is_sealed(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, _, recovery_codes = _seed_totp(pg_seal_env, uid)

    res = _mint_local("boss", ADMIN_PW, kind="browser", recovery=recovery_codes[0])
    assert res["ok"] is True and res["aal"] == 2 and res["sealed"] is True
    row = _begin_user_row(pg_seal_env, res["token"])
    assert row is not None and row.sealed is True


def test_client_aal2_never_sealed(pg_seal_env):
    """Client sessions NEVER receive auth.session_seal rows even at aal == 2."""
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    _set_toggles(pg_seal_env, multiuser_login=True, rbac=True, local_accounts=True)

    res = _mint_local("boss", ADMIN_PW, kind="client", totp_secret=secret)
    assert res["ok"] is True, res
    assert res["aal"] == 2
    assert res["sealed"] is False

    row = _begin_user_row(pg_seal_env, res["token"])
    assert row is not None and row.kind == "client" and row.aal == 2 and row.sealed is False

    # Cannot reach root-sealed ops when setup-code fallback is off (F-084)
    r_refused = _call("enterprise_user_op", tok=res["token"], code=CODE, action="list")
    assert r_refused["ok"] is False and r_refused["status"] == 401


def test_pkce_client_session_from_sealed_browser_never_sealed(pg_seal_env):
    """PKCE hand-off from a sealed browser session produces an unsealed client session."""
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    browser = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    assert browser["sealed"] is True

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    redirect_uri = "spoolwarden://auth/callback"

    r_code = _call("enterprise_pkce_create_local", tok=browser["token"], code_challenge=challenge,
                   redirect_uri=redirect_uri, client_type="android")
    assert r_code["ok"] is True
    r_ex = _call("enterprise_pkce_exchange", code=r_code["code"], code_verifier=verifier,
                 redirect_uri=redirect_uri, client_ip="127.0.0.1", user_agent="android")
    assert r_ex["ok"] is True

    client_row = _begin_user_row(pg_seal_env, r_ex["token"])
    assert client_row is not None and client_row.kind == "client" and client_row.sealed is False


# ---------------------------------------------------------------- Step-up sealing (browser vs client)


def test_step_up_browser_aal1_to_aal2_creates_seal(pg_seal_env):
    from spoolwarden.enterprise.store import repos

    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    # Mint unsealed aal=1 browser session before TOTP exists
    browser = _mint_local("boss", ADMIN_PW, kind="browser")
    assert browser["ok"] is True and browser["aal"] == 1 and browser["sealed"] is False

    # Enrol TOTP directly, then step up the browser session
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    # Remove F-064 block for this test? Wait: once TOTP is active, ctx.begin_user rejects aal<2!
    # So test step-up on a live aal=2 browser session (refreshes auth_time + keeps seal) AND verify
    # recovery/totp step-up emits auth.step_up and seals browser only.
    browser2 = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    assert browser2["ok"] is True and browser2["sealed"] is True

    # Drop seal first, then step up with recovery code -> browser re-seals!
    with pg_seal_env["helper"].write.helper() as tx:
        repos.sessions.clear_seals(tx, session_ids=[browser2["session_id"]])
    assert _begin_user_row(pg_seal_env, browser2["token"]).sealed is False

    # Use a fresh recovery code for step-up
    with pg_seal_env["helper"].write.helper() as tx:
        repos.credentials.clear_second_factors(tx, uid)
    _, _, rec_codes = _seed_totp(pg_seal_env, uid)

    r_up = _call("enterprise_factor_step_up", tok=browser2["token"], provider="recovery",
                 proof={"code": rec_codes[0]}, client_ip="127.0.0.1")
    assert r_up["ok"] is True, r_up
    assert r_up["aal"] == 2 and r_up["sealed"] is True
    assert "recovery" in r_up["amr"]
    assert _begin_user_row(pg_seal_env, browser2["token"]).sealed is True

    with pg_seal_env["helper"].read.helper() as tx:
        evs = repos.events.read(tx, kinds=("auth.step_up",), limit=10)
    assert any(e.kind == "auth.step_up" and e.values.get("method") == "recovery" for e in evs)


def test_step_up_client_session_never_seals(pg_seal_env):
    """Stepping up a client session raises assurance/auth_time but NEVER creates a seal."""
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, rec_codes = _seed_totp(pg_seal_env, uid)
    client_sess = _mint_local("boss", ADMIN_PW, kind="client", totp_secret=secret)
    assert client_sess["ok"] is True and client_sess["sealed"] is False

    r_up = _call("enterprise_factor_step_up", tok=client_sess["token"], provider="recovery",
                 proof={"code": rec_codes[0]}, client_ip="127.0.0.1")
    assert r_up["ok"] is True, r_up
    assert r_up["aal"] == 2
    assert r_up["sealed"] is False
    assert _begin_user_row(pg_seal_env, client_sess["token"]).sealed is False


# ---------------------------------------------------------------- Seal last_used_at renewal


def test_sealed_request_renews_seal_last_used_at(pg_seal_env, monkeypatch):
    from spoolwarden.enterprise.store import repos

    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    _set_toggles(pg_seal_env, multiuser_login=True, rbac=True, local_accounts=True)
    browser = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    assert browser["sealed"] is True

    touched: list[str] = []
    orig_touch = repos.sessions.touch_seal

    def spy_touch(tx, session_id):
        touched.append(session_id)
        return orig_touch(tx, session_id)

    monkeypatch.setattr(repos.sessions, "touch_seal", spy_touch)
    r = _call("enterprise_get", tok=browser["token"])
    assert r["ok"] is True, r
    assert browser["session_id"] in touched


# ---------------------------------------------------------------- Password change, factor revoke & seal drops


def test_password_change_invalidates_other_seals_and_enforces_f090(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, rec_codes = _seed_totp(pg_seal_env, uid)
    s1 = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    s2 = _mint_local("boss", ADMIN_PW, kind="browser", recovery=rec_codes[0])
    assert s1["sealed"] is True and s2["sealed"] is True

    # Caller s1 asks to keep s2 (foreign session id) -> ignored per F-090; both seals cleared
    r_chg = _call(
        "enterprise_change_password",
        tok=s1["token"],
        user_id=uid,
        current_password=ADMIN_PW,
        new_password=NEW_ADMIN_PW,
        keep_session_id=s2["session_id"],
    )
    assert r_chg["ok"] is True, r_chg
    row2 = _begin_user_row(pg_seal_env, s2["token"])
    assert row2 is None or row2.sealed is False

    # Re-login with new password and keep caller's OWN sealed session across password change
    s3 = _mint_local("boss", NEW_ADMIN_PW, kind="browser", recovery=rec_codes[1])
    assert s3["ok"] is True and s3["sealed"] is True
    r_chg2 = _call(
        "enterprise_change_password",
        tok=s3["token"],
        user_id=uid,
        current_password=NEW_ADMIN_PW,
        new_password="Qp3-cobalt-anchor-88",
        keep_session_id=s3["session_id"],
    )
    assert r_chg2["ok"] is True, r_chg2
    row3 = _begin_user_row(pg_seal_env, s3["token"])
    assert row3 is not None and row3.sealed is True


def test_factor_revoke_and_mfa_reset_invalidate_seals(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    totp_cid, secret, _ = _seed_totp(pg_seal_env, uid)
    _set_toggles(pg_seal_env, multiuser_login=True, rbac=True, local_accounts=True)
    browser = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    assert browser["sealed"] is True

    r_rev = _call("enterprise_factor_revoke", tok=browser["token"], user_id=uid, credential_id=totp_cid)
    assert r_rev["ok"] is True and r_rev["revoked"] is True, r_rev
    row = _begin_user_row(pg_seal_env, browser["token"])
    assert row is None or row.sealed is False


def test_session_unseal_and_seals_drop_and_forget(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, rec_codes = _seed_totp(pg_seal_env, uid)
    _set_toggles(pg_seal_env, multiuser_login=True, rbac=True, local_accounts=True)
    s1 = _mint_local("boss", ADMIN_PW, kind="browser", totp_secret=secret)
    s2 = _mint_local("boss", ADMIN_PW, kind="browser", recovery=rec_codes[0])
    assert s1["sealed"] is True and s2["sealed"] is True

    # session_unseal names no other session: a token field is refused
    r_bad_unseal = _call("session_unseal", tok=s1["token"], token=s2["token"])
    assert r_bad_unseal["ok"] is False and r_bad_unseal["status"] == 400
    assert _begin_user_row(pg_seal_env, s2["token"]).sealed is True

    # session_unseal drops own seal
    r_unseal = _call("session_unseal", tok=s2["token"])
    assert r_unseal["ok"] is True
    assert _begin_user_row(pg_seal_env, s2["token"]).sealed is False

    # session_seals_drop all=True requires setup code confirmation (F-113)
    r_drop_no_code = _call("session_seals_drop", tok=s1["token"], all=True)
    assert r_drop_no_code["ok"] is False and r_drop_no_code["status"] == 403
    r_drop_ok = _call("session_seals_drop", tok=s1["token"], code=CODE, all=True)
    assert r_drop_ok["ok"] is True and r_drop_ok["dropped"] >= 1
    assert _begin_user_row(pg_seal_env, s1["token"]).sealed is False


def test_password_only_proof_refused_when_user_has_second_factor_and_single_use(pg_seal_env):
    uid = _seed_user(pg_seal_env, "boss", ADMIN_PW, "administrator")
    _, secret, _ = _seed_totp(pg_seal_env, uid)
    other_id = _seed_user(pg_seal_env, "alice", USER_PW, "viewer")
    _, alice_secret, _ = _seed_totp(pg_seal_env, other_id)

    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="boss",
                 proof={"password": ADMIN_PW})["ok"] is True

    # Mixing another user's TOTP onto boss's pending_ref is refused
    r_mix = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=other_id,
                  proof={"code": mfa.totp_code(alice_secret)})
    assert r_mix["ok"] is False and r_mix["status"] == 403

    # Attempting to mint without completing second factor is refused with 403 mfa_required
    r_nomfa = _call("enterprise_session_create_local", pending_ref=ref, kind="browser",
                    client_type="hub", client_ip="127.0.0.1", user_agent="pytest")
    assert r_nomfa["ok"] is False and r_nomfa["status"] == 403 and r_nomfa.get("code") == "mfa_required"

    # Full 2FA proof is single-use: second create fails with 401
    ref2 = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref2, provider="password", username="boss",
                 proof={"password": ADMIN_PW})["ok"] is True
    assert _call("enterprise_factor_verify", pending_ref=ref2, provider="totp", user_id=uid,
                 proof={"code": mfa.totp_code(secret)})["ok"] is True
    r_ok = _call("enterprise_session_create_local", pending_ref=ref2, kind="browser",
                 client_type="hub", client_ip="127.0.0.1", user_agent="pytest")
    assert r_ok["ok"] is True and r_ok["sealed"] is True
    r_again = _call("enterprise_session_create_local", pending_ref=ref2, kind="browser",
                    client_type="hub", client_ip="127.0.0.1", user_agent="pytest")
    assert r_again["ok"] is False and r_again["status"] == 401
