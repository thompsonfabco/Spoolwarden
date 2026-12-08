"""Proving tests: root helper on PostgreSQL, universal local verification, PKCE, code grants,
admins_local_only refusals, B-04 subset enforcement, and Enterprise-ON vs Enterprise-OFF event paths."""
from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import secrets
from pathlib import Path

import pytest

from spoolwarden import config, event_sink, helper as setup_helper, pairing, setup_code, trusted
from spoolwarden.helper import _auth_crypto, _auth_factors, access as helper_access, ops_enterprise_policy, tx as helper_tx
from spoolwarden.enterprise import mfa, policy, rbac, secrets_store

CODE = "24681357"
ADMIN_PW = "Tq7-zebra-lantern-91"
USER_PW = "Kx4-orchid-harbor-52"
MGR_PW = "Lm8-copper-meadow-63"

RETIRED_OPS = (
    "enterprise_auth_local",
    "enterprise_auth_mfa",
    "enterprise_mfa_enrol_begin",
    "enterprise_mfa_enrol_confirm",
    "enterprise_mfa_enrol_code",
    "enterprise_mfa_set",
    "session_seal",
)

NEW_OPS = (
    "enterprise_factor_begin",
    "enterprise_factor_verify",
    "enterprise_session_create_local",
    "enterprise_pkce_create_local",
    "enterprise_pkce_exchange",
    "enterprise_factor_step_up",
    "enterprise_factor_enrol_begin",
    "enterprise_factor_enrol_confirm",
    "enterprise_factor_revoke",
    "enterprise_enrol_code_issue",
    "enterprise_ldap_claim",
)


# ---------------------------------------------------------------- Static & Enterprise-OFF contract checks


def test_retired_legacy_ops_deleted():
    for op in RETIRED_OPS:
        assert op not in setup_helper.OPS, f"retired op {op} still in OPS"
        assert op not in setup_helper._SCHEMAS, f"retired op {op} still in _SCHEMAS"
        assert op not in setup_helper.NO_CODE_OPS, f"retired op {op} still in NO_CODE_OPS"
        assert op not in helper_access._SELF_OPS, f"retired op {op} still in _SELF_OPS"
        assert op not in helper_access._ENTERPRISE_OP_PERMS, f"retired op {op} still in _ENTERPRISE_OP_PERMS"
        r = setup_helper.handle({"op": op})
        assert r["ok"] is False and r["status"] == 400


def test_all_new_ops_registered_and_classified():
    classified = (
        set(setup_helper.NO_CODE_OPS)
        | set(helper_access._BREAK_GLASS_OPS)
        | set(helper_access._CODE_OUTSIDE_MAP_OPS)
        | set(helper_access._SELF_OPS)
        | set(helper_access._ENTERPRISE_OP_PERMS)
    )
    for op in NEW_OPS:
        assert op in setup_helper.OPS, f"missing new op {op} in OPS"
        assert op in setup_helper._SCHEMAS, f"missing new op {op} in _SCHEMAS"
        assert op in classified, f"new op {op} lacks access classification"
    for op in setup_helper.OPS:
        assert op in setup_helper._SCHEMAS, f"op {op} missing from _SCHEMAS"
        assert op in classified, f"op {op} missing access classification"


def test_zero_sql_and_zero_psycopg_in_setup_helper():
    for src_path in sorted(Path(setup_helper.__file__).parent.glob("*.py")):
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        imports_apply = any(isinstance(n, ast.ImportFrom) and n.module == "spoolwarden"
                            and any(a.name == "apply" for a in n.names) for n in ast.walk(tree))  # `apply` is spoolwarden.apply
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("psycopg"), f"direct psycopg import in {src_path}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("psycopg"), f"direct psycopg import in {src_path}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                # `apply.execute([action])` runs the apply module's actions (the D7 switch rewrite): not a database cursor
                is_apply = isinstance(node.func.value, ast.Name) and node.func.value.id == "apply" and imports_apply
                assert node.func.attr != "execute" or is_apply, f"direct SQL execute() call in {src_path}:{node.lineno}"
        assert "psycopg" not in src


def test_seal_min_aal_replaces_legacy_constant():
    assert helper_access.SEAL_MIN_AAL == 2
    assert not hasattr(setup_helper, "SEAL_ON_PASSWORD_WHEN_NO_FACTOR")


def test_enterprise_off_reply_event_path_intact(tmp_path, monkeypatch):
    """Plan Review 2 change 1: base install (Enterprise OFF) keeps ReplySink and store_reply_events intact."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    config.save({"placement": {"box_count": 2}, "modules": {}})
    setup_code.write(CODE)
    event_sink.set_sink(None)

    reply = setup_helper.handle({
        "op": "general",
        "key": "server_name",
        "value": "Workshop Hub",
        "code": CODE,
        "client": "127.0.0.1",
    })
    assert reply["ok"] is True, reply
    assert "events" in reply and any(ev["kind"] == "settings.changed" for ev in reply["events"])

    captured: list[tuple] = []

    class _RecSink(event_sink.NullSink):
        def write(self, kind, subject, actor=None, data=None, **kw):
            captured.append((kind, subject, data, actor))
            return {"kind": kind}

    event_sink.set_sink(_RecSink())
    try:
        stored = setup_helper.store_reply_events(reply)
    finally:
        event_sink.set_sink(None)
    assert stored >= 1
    assert "events" not in reply
    assert any(c[0] == "settings.changed" for c in captured)


# ---------------------------------------------------------------- PostgreSQL-backed helper test harness


@pytest.fixture
def pg_helper_env(pg_store, tmp_path, monkeypatch):
    """Configure a PostgreSQL-backed Enterprise environment for root helper proving tests."""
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

    # Seed baseline policy document in PostgreSQL via helper write handle
    helper_store = pg_store["helper"]
    with helper_store.write.helper() as tx:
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


def _seed_local_user(pg_store, username: str, password: str, role_id: str = "administrator") -> str:
    from spoolwarden.enterprise.store import repos
    phc = _auth_crypto._hash_password_phc(password)
    with pg_store["helper"].write.helper() as tx:
        rec = repos.users.create_local(
            tx, username=username, display_name=username, email="", role_id=role_id, phc=phc,
        )
        return rec.id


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


def _set_policy_toggles(pg_store, **toggles) -> None:
    with pg_store["helper"].write.helper() as tx:
        pol = helper_tx._pg_load_policy(tx)
        pol["toggles"].update(toggles)
        ops_enterprise_policy._pg_save_policy(
            tx, pol, actor_type="cli", actor_id="test", actor_name="test", reason="test",
        )


def _mint_sealed_browser(username: str, password: str, totp_secret: str) -> dict:
    ref = secrets.token_urlsafe(24)
    r1 = _call("enterprise_factor_verify", pending_ref=ref, provider="password", username=username,
               proof={"password": password})
    assert r1["ok"] is True and r1["verified"] is True, r1
    r2 = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=r1["user_id"],
               proof={"code": mfa.totp_code(totp_secret)})
    assert r2["ok"] is True and r2["verified"] is True, r2
    r3 = _call("enterprise_session_create_local", pending_ref=ref, kind="browser",
               client_type="hub", client_ip="127.0.0.1", user_agent="pytest")
    assert r3["ok"] is True and r3["sealed"] is True, r3
    return r3


# ---------------------------------------------------------------- Enterprise-ON direct events & spooling


def test_enterprise_on_bypasses_reply_sink_and_writes_directly_to_pg(pg_helper_env):
    from spoolwarden.enterprise.store import repos

    r = _call(
        "enterprise_user_op",
        code=CODE,
        action="create",
        username="alice",
        password=USER_PW,
        role="viewer",
    )
    assert r["ok"] is True, r
    assert "events" not in r

    with pg_helper_env["helper"].read.helper() as tx:
        evs = repos.events.read(tx, kinds=("enterprise.user_changed",), limit=20)
    assert any(e.kind == "enterprise.user_changed" and e.values.get("target") == "alice" for e in evs)


def test_enterprise_on_spools_root_events_when_db_unreachable(pg_helper_env, monkeypatch):
    from spoolwarden.enterprise.store import audit_spool, errors as store_errors

    spooled: list[dict] = []

    def fake_spool(**kw):
        spooled.append(kw)
        return kw.get("spool_id")

    monkeypatch.setattr(audit_spool, "spool_event", fake_spool)

    def broken_store():
        raise store_errors.StoreUnavailable("db down")

    monkeypatch.setattr(helper_tx, "_store", broken_store)
    ent_tok = helper_tx._ENT_ON_REQ.set(True)
    try:
        helper_tx._emit_code_used("check", {"client": "10.0.0.1"}, "code_only")
    finally:
        helper_tx._ENT_ON_REQ.reset(ent_tok)

    assert len(spooled) == 1
    assert spooled[0]["source"] == "root"
    assert spooled[0]["kind"] == "auth.setup_code_used"
    assert setup_helper._REPLY_EVENTS == []


# ---------------------------------------------------------------- Updated `check`


def test_check_issues_code_grant_on_explicit_code_and_trusted_token(pg_helper_env):
    # Explicit setup code -> 60 s auth.code_grant
    r_code = _call("check", code=CODE, client="10.1.2.3")
    assert r_code["ok"] is True, r_code
    assert "events" not in r_code
    assert isinstance(r_code.get("grant_ref"), str) and len(r_code["grant_ref"]) >= 32
    assert r_code["admin_level"] is True
    assert isinstance(r_code["expires_at"], float)

    grant_hash = hashlib.sha256(r_code["grant_ref"].encode("utf-8")).digest()
    with pg_helper_env["service"].read.setup_code(grant_hash, "10.1.2.3") as (_tx, ok):
        assert ok is True
    with pg_helper_env["service"].read.setup_code(grant_hash, "10.9.9.9") as (_tx, ok):
        assert ok is False                      # another client cannot open the grant

    # Trusted computer token -> ALSO creates a 60 s auth.code_grant
    r_add = _call("trust_add", code=CODE, name="Desk Browser", client="10.1.2.3")
    assert r_add["ok"] is True, r_add
    trust_tok = trusted.PREFIX + r_add["token"]

    r_trust = _call("check", code=trust_tok, client="10.1.2.3")
    assert r_trust["ok"] is True, r_trust
    assert isinstance(r_trust.get("grant_ref"), str) and len(r_trust["grant_ref"]) >= 32
    assert r_trust["admin_level"] is True
    trust_grant_hash = hashlib.sha256(r_trust["grant_ref"].encode("utf-8")).digest()
    with pg_helper_env["service"].read.setup_code(trust_grant_hash, "10.1.2.3") as (_tx, ok):
        assert ok is True

    # Under multiuser_login, trusted token is refused
    _seed_local_user(pg_helper_env, "boss", ADMIN_PW, "administrator")
    _set_policy_toggles(pg_helper_env, multiuser_login=True)
    r_refused = _call("check", code=trust_tok, client="10.1.2.3")
    assert r_refused["ok"] is False and r_refused["status"] == 401 and r_refused.get("trust_gone") is True


# ---------------------------------------------------------------- Factor begin / verify & failure gate


def test_factor_begin_and_verify_password_totp_recovery_and_gate(pg_helper_env):
    uid = _seed_local_user(pg_helper_env, "alice", USER_PW, "viewer")
    _cid, totp_secret, recovery_codes = _seed_totp(pg_helper_env, uid)

    ref = secrets.token_urlsafe(24)
    for prov in ("password", "totp", "recovery"):
        rb = _call("enterprise_factor_begin", pending_ref=ref, provider=prov, username="alice")
        assert rb["ok"] is True and rb["challenge"]["provider_id"] == prov

    r_unk = _call("enterprise_factor_begin", pending_ref=ref, provider="sms")
    assert r_unk["ok"] is False and r_unk["status"] == 400 and r_unk.get("code") == "provider_unknown"

    # Wrong password returns 401 invalid_credentials; unknown user returns identical 401
    r_bad = _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="alice",
                  proof={"password": "wrong-password-1234"})
    assert r_bad["ok"] is False and r_bad["status"] == 401 and r_bad.get("code") == "invalid_credentials"
    r_ghost = _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="nobody",
                    proof={"password": "wrong-password-1234"})
    assert r_ghost["ok"] is False and r_ghost["status"] == 401 and r_ghost.get("code") == "invalid_credentials"

    # Good password + good TOTP
    r_pw = _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="alice",
                 proof={"password": USER_PW})
    assert r_pw["ok"] is True and r_pw["verified"] is True and r_pw["amr"] == ["pwd"] and r_pw["satisfied"] == ["password"]

    code_now = mfa.totp_code(totp_secret)
    r_totp = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=uid,
                   proof={"code": code_now})
    assert r_totp["ok"] is True and r_totp["verified"] is True and r_totp["amr"] == ["otp"]
    assert set(r_totp["satisfied"]) == {"password", "totp"}

    # Replay of same TOTP time step is refused
    r_replay = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=uid,
                     proof={"code": code_now})
    assert r_replay["ok"] is False and r_replay["status"] == 401

    # Single-use recovery code works once, then fails (after the password: the helper takes the account from the
    # pending sign-in's proof, never from the service's user_id)
    ref2 = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref2, provider="password", username="alice",
                 proof={"password": USER_PW})["ok"] is True
    r_rec = _call("enterprise_factor_verify", pending_ref=ref2, provider="recovery", user_id=uid,
                  proof={"code": recovery_codes[0]})
    assert r_rec["ok"] is True and r_rec["verified"] is True and r_rec["amr"] == ["recovery"]
    r_rec2 = _call("enterprise_factor_verify", pending_ref=ref2, provider="recovery", user_id=uid,
                   proof={"code": recovery_codes[0]})
    assert r_rec2["ok"] is False and r_rec2["status"] == 401

    # Exhausting helper failure gate triggers 429 rate_limited with wait_s > 0
    for _ in range(_auth_crypto._HELPER_FREE_FAILS + 1):
        res = _call("enterprise_factor_verify", pending_ref=ref2, provider="password", username="alice",
                    proof={"password": "bad-attempt-password"})
        if res["status"] == 429:
            assert res.get("code") == "rate_limited" and int(res.get("wait_s") or 0) > 0
            break
    else:
        pytest.fail("expected 429 rate_limited from helper failure gate")


# ---------------------------------------------------------------- PKCE create & exchange (D-08)


def test_pkce_create_local_and_exchange_real_first_factor_method(pg_helper_env):
    uid = _seed_local_user(pg_helper_env, "bob", USER_PW, "viewer")
    _cid, totp_secret, _ = _seed_totp(pg_helper_env, uid)
    sess = _mint_sealed_browser("bob", USER_PW, totp_secret)

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    redirect_uri = "http://127.0.0.1:43210/callback"

    r_create = _call(
        "enterprise_pkce_create_local",
        tok=sess["token"],
        code_challenge=challenge,
        redirect_uri=redirect_uri,
        client_type="pc-sync",
    )
    assert r_create["ok"] is True and r_create.get("code"), r_create

    # Wrong verifier is rejected
    r_bad = _call(
        "enterprise_pkce_exchange",
        code=r_create["code"],
        code_verifier="wrong-verifier-" + ("x" * 35),
        redirect_uri=redirect_uri,
        client_ip="127.0.0.1",
        user_agent="sw_sync/1",
    )
    assert r_bad["ok"] is False and r_bad["status"] == 401 and r_bad.get("code") == "invalid_code"

    # Re-issue code and exchange cleanly
    r_create2 = _call(
        "enterprise_pkce_create_local",
        tok=sess["token"],
        code_challenge=challenge,
        redirect_uri=redirect_uri,
        client_type="pc-sync",
    )
    assert r_create2["ok"] is True
    r_ex = _call(
        "enterprise_pkce_exchange",
        code=r_create2["code"],
        code_verifier=verifier,
        redirect_uri=redirect_uri,
        client_ip="127.0.0.1",
        user_agent="sw_sync/1",
    )
    assert r_ex["ok"] is True, r_ex
    assert r_ex["user_id"] == uid
    # D-08: real first-factor auth_method, NEVER "pkce"
    assert r_ex["auth_method"] == "local"
    assert r_ex["aal"] == 2
    assert set(r_ex["amr"]) == {"pwd", "otp"}

    # Single use: second exchange fails
    r_ex2 = _call(
        "enterprise_pkce_exchange",
        code=r_create2["code"],
        code_verifier=verifier,
        redirect_uri=redirect_uri,
        client_ip="127.0.0.1",
        user_agent="sw_sync/1",
    )
    assert r_ex2["ok"] is False and r_ex2["status"] == 401


# ---------------------------------------------------------------- B-04 subset check & enrolment / revocation


def test_enrol_code_issue_b04_subset_enforcement_and_enrolment(pg_helper_env):
    from spoolwarden.enterprise.store import repos

    with pg_helper_env["helper"].write.helper() as tx:
        # the delegated manager holds everything a viewer holds plus enterprise.users RW: a viewer's role is
        # within it (the subset rule compares every function), an operator's or an administrator's is not
        repos.roles.create_role(
            tx, role_id="usermgr", name="User manager",
            sections=dict(rbac.BUILTIN_ROLES["viewer"]["sections"]),
            functions={**rbac.BUILTIN_ROLES["viewer"]["functions"], "enterprise.users": rbac.RW},
        )
    boss_id = _seed_local_user(pg_helper_env, "boss", ADMIN_PW, "administrator")
    _seed_totp(pg_helper_env, boss_id)
    mgr_id = _seed_local_user(pg_helper_env, "mgr", MGR_PW, "usermgr")
    _, mgr_secret, _ = _seed_totp(pg_helper_env, mgr_id)
    viewer_id = _seed_local_user(pg_helper_env, "carol", USER_PW, "viewer")
    operator_id = _seed_local_user(pg_helper_env, "oscar", USER_PW, "operator")
    _set_policy_toggles(pg_helper_env, multiuser_login=True, rbac=True, local_accounts=True)

    mgr_sess = _mint_sealed_browser("mgr", MGR_PW, mgr_secret)

    # B-04: delegated manager CANNOT issue enrolment code for an administrator
    r_denied = _call("enterprise_enrol_code_issue", tok=mgr_sess["token"], user_id=boss_id)
    assert r_denied["ok"] is False and r_denied["status"] == 403, r_denied
    # ... nor for an account whose role exceeds the manager's (operator: RW sections the manager holds RO)
    r_over = _call("enterprise_enrol_code_issue", tok=mgr_sess["token"], user_id=operator_id)
    assert r_over["ok"] is False and r_over["status"] == 403, r_over

    # Delegated manager CAN issue enrolment code for viewer
    r_code = _call("enterprise_enrol_code_issue", tok=mgr_sess["token"], user_id=viewer_id)
    assert r_code["ok"] is True and r_code.get("enrol_code") and r_code["ttl_s"] == 900, r_code

    # Viewer signs in (aal=1) and enrols TOTP via helper
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="carol",
                 proof={"password": USER_PW})["ok"] is True
    v_sess = _call("enterprise_session_create_local", pending_ref=ref, kind="browser",
                   client_type="hub", client_ip="127.0.0.1", user_agent="pytest")
    assert v_sess["ok"] is True and v_sess["sealed"] is False

    # Wrong enrolment code fails without consuming the valid one
    r_bad_ec = _call("enterprise_factor_enrol_begin", tok=v_sess["token"], provider="totp",
                     user_id=viewer_id, enrol_code="0000-0000-0000-0000")
    assert r_bad_ec["ok"] is False and r_bad_ec["status"] == 403

    r_begin = _call("enterprise_factor_enrol_begin", tok=v_sess["token"], provider="totp",
                    user_id=viewer_id, enrol_code=r_code["enrol_code"])
    assert r_begin["ok"] is True and r_begin["credential_id"].startswith("cr_"), r_begin
    secret = r_begin["data"]["secret"]
    assert len(r_begin["data"]["recovery_codes"]) == 10

    r_conf = _call("enterprise_factor_enrol_confirm", tok=v_sess["token"], provider="totp",
                   user_id=viewer_id, credential_id=r_begin["credential_id"],
                   proof={"code": mfa.totp_code(secret)})
    assert r_conf["ok"] is True and r_conf["credential"]["id"] == r_begin["credential_id"], r_conf

    # Revocation: trusted-browser token is always refused; under multi-user login (on here) it is no login at all,
    # the answer every op gives it (401, the page forgets the token: test_f006_trusted_computer_token_is_refused_...)
    r_trust_rev = _call("enterprise_factor_revoke", tok=v_sess["token"], code=trusted.PREFIX + "abc",
                        user_id=viewer_id, credential_id=r_begin["credential_id"])
    assert r_trust_rev["ok"] is False and r_trust_rev["status"] == 401 and r_trust_rev.get("trust_gone") is True

    # When policy requires MFA, self-revocation of the last second factor is refused with 409 last_factor_required
    _set_policy_toggles(pg_helper_env, mfa_require_all_local=True)
    # Remove recovery credential first so TOTP is the sole remaining second factor, or check last_factor_required
    with pg_helper_env["helper"].write.helper() as tx:
        for c in repos.credentials.list_meta(tx, viewer_id, cred_type="recovery_codes", state="active"):
            repos.credentials.revoke_credential(tx, viewer_id, c.id)
    r_last = _call("enterprise_factor_revoke", tok=v_sess["token"], user_id=viewer_id,
                   credential_id=r_begin["credential_id"])
    assert r_last["ok"] is False and r_last["status"] == 409 and r_last.get("code") == "last_factor_required"


# ---------------------------------------------------------------- LDAP claim


def test_enterprise_ldap_claim(pg_helper_env):
    from spoolwarden.enterprise.store import repos

    boss_id = _seed_local_user(pg_helper_env, "boss", ADMIN_PW, "administrator")
    _, boss_secret, _ = _seed_totp(pg_helper_env, boss_id)
    with pg_helper_env["helper"].write.helper() as tx:
        pol = helper_tx._pg_load_policy(tx)
        pol["toggles"]["multiuser_login"] = True
        pol["toggles"]["rbac"] = True
        pol["ldap"]["url"] = "ldaps://dc-new.corp.example:636"
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="cli", actor_id="test", actor_name="test", reason="ldap")
        u1 = repos.users.create_external(
            tx, source="ldap", issuer="ldap:dc-old.corp.example", subject="uid=jdoe,dc=corp",
            username="jdoe", display_name="Jane Doe", email="jdoe@corp.example", role_id="viewer",
        )

    boss_sess = _mint_sealed_browser("boss", ADMIN_PW, boss_secret)
    r = _call("enterprise_ldap_claim", tok=boss_sess["token"], old_host="dc-old.corp.example")
    assert r["ok"] is True and r["claimed_ids"] == [u1.id], r
    with pg_helper_env["helper"].read.helper() as tx:
        updated = repos.users.get_by_id(tx, u1.id)
    assert updated is not None and updated.issuer == "ldap:dc-new.corp.example"


# ---------------------------------------------------------------- admins_local_only refusals (§5.6(b)#5)


def test_admins_local_only_refusals_in_user_and_role_ops(pg_helper_env):
    from spoolwarden.enterprise.store import repos

    boss_id = _seed_local_user(pg_helper_env, "boss", ADMIN_PW, "administrator")
    _, boss_secret, _ = _seed_totp(pg_helper_env, boss_id)
    with pg_helper_env["helper"].write.helper() as tx:
        repos.roles.create_role(
            tx, role_id="customops", name="Custom Ops",
            sections={"spools": rbac.RO}, functions={},
        )
        sso_u = repos.users.create_external(
            tx, source="saml", issuer="https://idp.example", subject="sso-alice",
            username="sso_alice", display_name="SSO Alice", email="alice@example.com", role_id="customops",
        )
        pol = helper_tx._pg_load_policy(tx)
        pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "admins_local_only": True})
        pol["saml"]["idp_entity_id"] = "https://idp.example"
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="cli", actor_id="test", actor_name="test", reason="local-only")

    boss_sess = _mint_sealed_browser("boss", ADMIN_PW, boss_secret)

    # 1. Creating a non-local user with administrator role -> 403 admins_local_only naming account
    r_create = _call(
        "enterprise_user_op", tok=boss_sess["token"],
        action="create", username="sso_boss", source="saml",
        external_id="https://idp.example|sso-boss", role="administrator",
    )
    assert r_create["ok"] is False and r_create["status"] == 403
    assert r_create.get("code") == "admins_local_only" and "sso_boss" in r_create["error"]

    # 2. Promoting an existing non-local user to administrator -> 403 admins_local_only naming account
    r_upd = _call(
        "enterprise_user_op", tok=boss_sess["token"],
        action="update", user_id=sso_u.id, role="administrator",
    )
    assert r_upd["ok"] is False and r_upd["status"] == 403
    assert r_upd.get("code") == "admins_local_only" and "sso_alice" in r_upd["error"]

    # 3. Updating a role held by a non-local user to become admin-class -> 403 admins_local_only naming account
    r_role = _call(
        "enterprise_role_op", tok=boss_sess["token"],
        action="update", id="customops",
        functions={"enterprise.toggles": rbac.RW},
    )
    assert r_role["ok"] is False and r_role["status"] == 403
    assert r_role.get("code") == "admins_local_only" and "sso_alice" in r_role["error"]


# ---------------------------------------------------------------- StoreUnavailable -> 503


def test_store_unavailable_maps_to_503_ent_db_unavailable(pg_helper_env, monkeypatch):
    from spoolwarden.enterprise.store import errors as store_errors

    def down():
        raise store_errors.StoreUnavailable("connection refused")

    monkeypatch.setattr(helper_tx, "_store", down)
    monkeypatch.setattr(_auth_factors, "_store", down)
    r = _call("enterprise_factor_begin", pending_ref="abc", provider="password")
    assert r["ok"] is False and r["status"] == 503 and r.get("code") == "ent_db_unavailable"

    def restore_pending():
        raise store_errors.RestorePendingError("restore pending")

    monkeypatch.setattr(helper_tx, "_store", restore_pending)
    monkeypatch.setattr(_auth_factors, "_store", restore_pending)
    r2 = _call("enterprise_factor_begin", pending_ref="abc", provider="password")
    assert r2["ok"] is False and r2["status"] == 503 and r2.get("code") == "restore_incomplete"


# ---------------------------------------------------------------- provider-neutral helper (RF-040)


def test_rf040_helper_takes_the_account_from_the_proof_not_from_the_service(pg_helper_env):
    """Before: the helper checked a second factor against whatever `user_id` the service sent, with no first factor
    on the pending sign-in, and a password against `user_id` over the typed name. Now the account is the one the
    pending sign-in's proof holds (or, for a first factor, the typed name); a `user_id` that disagrees is refused."""
    alice = _seed_local_user(pg_helper_env, "alice", USER_PW, "viewer")
    _seed_local_user(pg_helper_env, "bob", MGR_PW, "viewer")
    _cid, secret, codes = _seed_totp(pg_helper_env, alice)

    # a second factor with no first factor on this pending sign-in: the service's user_id names nobody here
    ref = secrets.token_urlsafe(24)
    r_totp = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=alice,
                   proof={"code": mfa.totp_code(secret)})
    assert r_totp["ok"] is False and r_totp["status"] == 401, r_totp
    r_rec = _call("enterprise_factor_verify", pending_ref=ref, provider="recovery", user_id=alice,
                  proof={"code": codes[0]})
    assert r_rec["ok"] is False and r_rec["status"] == 401, r_rec

    # the typed name decides a first factor; a user_id naming another account is refused, not checked
    r_pw = _call("enterprise_factor_verify", pending_ref=secrets.token_urlsafe(24), provider="password",
                 username="bob", user_id=alice, proof={"password": USER_PW})
    assert r_pw["ok"] is False and r_pw["status"] == 403, r_pw

    # bob's pending sign-in: alice's user_id and her own valid code are refused
    ref_b = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref_b, provider="password", username="bob",
                 proof={"password": MGR_PW})["ok"] is True
    r_mix = _call("enterprise_factor_verify", pending_ref=ref_b, provider="recovery", user_id=alice,
                  proof={"code": codes[0]})
    assert r_mix["ok"] is False and r_mix["status"] == 403, r_mix

    # none of those spent alice's recovery code: after her own password it works, once
    ref_a = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref_a, provider="password", username="alice",
                 proof={"password": USER_PW})["ok"] is True
    ok = _call("enterprise_factor_verify", pending_ref=ref_a, provider="recovery", proof={"code": codes[0]})
    assert ok["ok"] is True and ok["user_id"] == alice and ok["amr"] == ["recovery"], ok


def test_rf040_builtin_factors_are_checked_by_their_providers(pg_helper_env, monkeypatch):
    """Before: the helper's own password, TOTP and recovery code ran and the providers were never called. Now each
    built-in factor, at sign-in and at step-up, is its registered provider's `verify`, run as root."""
    from spoolwarden.enterprise.auth.providers import PasswordProvider, RecoveryProvider, TotpProvider

    calls: list[str] = []
    for cls in (PasswordProvider, TotpProvider, RecoveryProvider):
        real = cls._verify_in_helper

        def _spy(self, *a, _real=real, **kw):
            calls.append(self.id)
            return _real(self, *a, **kw)

        monkeypatch.setattr(cls, "_verify_in_helper", _spy)

    uid = _seed_local_user(pg_helper_env, "carol", USER_PW, "viewer")
    _cid, secret, codes = _seed_totp(pg_helper_env, uid)
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="carol",
                 proof={"password": USER_PW})["ok"] is True
    # the kit also names the account (user_id); the helper only checks it against the proof's
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=uid,
                 proof={"code": mfa.totp_code(secret)})["ok"] is True
    ref2 = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref2, provider="password", username="carol",
                 proof={"password": USER_PW})["ok"] is True
    assert _call("enterprise_factor_verify", pending_ref=ref2, provider="recovery", user_id=uid,
                 proof={"code": codes[0]})["ok"] is True
    assert calls == ["password", "totp", "password", "recovery"], calls

    # a wrong code keeps its try; a refusal before any check (no code) gives it back
    from spoolwarden.enterprise.store import repos
    def _recent() -> int:
        with pg_helper_env["helper"].write.helper() as tx:
            _aid, recent = repos.credentials.helper_attempt_reserve(tx, uid, 3600, 1000, 900)
            repos.credentials.helper_attempt_refund(tx, _aid)
        return int(recent)
    before = _recent()
    ref3 = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref3, provider="password", username="carol",
                 proof={"password": USER_PW})["ok"] is True
    r_bad = _call("enterprise_factor_verify", pending_ref=ref3, provider="totp", proof={"code": "000000"})
    assert r_bad["ok"] is False and r_bad["status"] == 401 and r_bad["error"] == "invalid MFA code", r_bad
    r_empty = _call("enterprise_factor_verify", pending_ref=ref3, provider="totp", proof={})
    assert r_empty["ok"] is False and r_empty["status"] == 400, r_empty
    assert _recent() == before + 1
