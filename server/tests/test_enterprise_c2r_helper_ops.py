"""The root helper on the findings of the second review of the rework: the administrator floor on ops that name no
account, the recent-proof window on the pairing jobs and on a password change of any session, every other session's
seal kept to the built-in administrator, the last-administrator rule read in the writing transaction, a required
redirect_uri at the PKCE exchange, a settings read error counted as Enterprise on, a read floor on the Hub lists, a
sign-out that names no other session, refusals with an event and a user, delegated credential-returning creates, the
LDAP pass's per-account checks for a Hub caller, and the pin naming the files a restore writes.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import enterprise_seal
import pytest
from test_enterprise_r12_helper_ops import (  # noqa: F401  (enterprise_env is a fixture)
    _LDAP_CFG,
    ADMIN_PW,
    CODE,
    OPS_PW,
    _age,
    _call,
    _multiuser,
    _role_user,
    _set_sessions,
    enterprise_env,
)

from spoolwarden import audit_read, backup, config, events, helper as setup_helper
from spoolwarden.helper import (
    _access_floors,
    _auth_users,
    access as helper_access,
    ops_backup,
    ops_enterprise_secrets,
    tx as helper_tx,
)
from spoolwarden.enterprise import mfa, policy, rbac, scheduler, sessions, users
from spoolwarden.enterprise.store.errors import PermissionDenied

NEW_PW = "Nw7-harbor-violet-55"


def _events(kind: str) -> list[dict]:
    evs = events.read(since=0, limit=events.LIMIT_MAX, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [e for e in evs if e["kind"] == kind]


def _toggles(**values) -> None:
    pol = policy.load_policy()
    pol["toggles"].update(values)
    policy.save_policy(pol)


# ---------------------------------------------------------------- RG-002: the administrator floor, target or not


def test_rg002_admin_min_aal_3_is_applied_to_ops_that_name_no_account(enterprise_env):
    """Reviewer A's proof: with the administrator floor at 3 and a sealed aal-2 built-in administrator session,
    `enterprise_role_op create` and `enterprise_policy_set` answered 200; only the op naming another account was
    refused."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    peer = users.create_user("peer", "viewer", password=OPS_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    assert sessions.validate_session(tok, touch=False)["aal"] == 2
    _set_sessions(admin_min_aal=3)
    r = _call("enterprise_user_op", tok, action="update", user_id=peer["id"], active=False)
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r["error"], r
    r = _call("enterprise_role_op", tok, action="create", id="r3", name="R3", sections={"spools": 1})
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r["error"], r
    assert rbac.get_role("r3") is None
    r = _call("enterprise_policy_set", tok, toggles={"mfa_require_admins": False})
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r["error"], r
    # the built-in administrator's ops outside the map (with the code) meet the same floor
    r = _call("trust_list", tok, code=CODE)
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r["error"], r
    _set_sessions(admin_min_aal=2)
    assert _call("enterprise_role_op", tok, action="create", id="r3", name="R3",
                 sections={"spools": 1}).get("ok") is True
    assert _call("trust_list", tok, code=CODE).get("ok") is True


def test_rg002_reads_and_everyday_ops_keep_no_floor():
    assert _access_floors._needs_admin_function_floor("enterprise_user_op", {"action": "list"}) is False
    assert _access_floors._needs_admin_function_floor("enterprise_get", {}) is False
    assert _access_floors._needs_admin_function_floor("journal", {}) is False
    assert _access_floors._needs_admin_function_floor("job", {"name": "library_update"}) is False
    assert _access_floors._needs_admin_function_floor("enterprise_role_op", {"action": "create"}) is True
    assert _access_floors._needs_admin_function_floor("setting", {}) is True
    assert _access_floors._needs_admin_function_floor("job", {"name": "backup"}) is True


# ---------------------------------------------------------------- RG-028: the pairing jobs in the window


@pytest.mark.parametrize("name", ["station_pair", "local_intake_install"])
def test_rg028_the_pairing_jobs_are_in_the_recent_proof_window(name):
    """Before: `_FRESH_PROOF_JOBS` held only update and rollback; both pairing jobs ran on a seal of any age."""
    assert _access_floors._needs_fresh_proof("job", {"name": name}) is True


def test_rg028_a_stale_seal_cannot_pair_a_station(enterprise_env, pg_role_conn):
    """Before: the job started (200) on a seal whose factor was 2000 s old."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    _age(pg_role_conn, tok, 2000)
    r = _call("job", tok, name="station_pair")
    assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "step_up_required", r
    assert _call("job", tok, name="station_pair", code=CODE).get("ok") is True     # the code stands in


# ---------------------------------------------------------------- RG-030: other sessions' seals


def test_rg030_a_list_of_other_seals_needs_the_builtin_administrator_with_the_code(enterprise_env):
    """Before: under multi-user login with the fallback off, the setup code alone dropped any listed seal (all
    of them, listed one by one); only `all: true` needed the built-in administrator's session."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    other_tok, other = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("session_seals_forget", code=CODE, session_ids=[other["session_id"]])
    assert r.get("ok") is False and r["status"] == 403, r
    assert sessions.validate_session(other_tok, touch=False)["sealed"] is True
    ops_tok = _role_user("usersrw", {"enterprise.users": rbac.RW}, "ops")
    r = _call("session_seals_forget", ops_tok, code=CODE, session_ids=[other["session_id"]])
    assert r.get("ok") is False and r["status"] == 403, r
    r = _call("session_seals_forget", boss_tok, code=CODE, session_ids=[other["session_id"]])
    assert r.get("ok") is True, r
    assert sessions.validate_session(other_tok, touch=False)["sealed"] is False


# ---------------------------------------------------------------- RG-029: the last administrator, read in the write


def test_rg029_the_last_admin_check_reads_the_target_in_the_writing_transaction(enterprise_env, monkeypatch):
    """Before: `removing_builtin` came from the read before the write transaction: a target promoted to the only
    built-in administrator after that read was disabled (ok), leaving none who can sign in."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tgt = users.create_user("tess", "viewer", password=OPS_PW)
    _toggles(local_accounts=True)
    real = _auth_users._resolve_enterprise_user_pg

    def stale_then_promote(req, tx=None):
        rec = real(req, tx=tx)                      # read as a viewer
        users.update_user(tgt["id"], role="administrator")
        users.update_user(boss["id"], role="viewer")
        return rec
    monkeypatch.setattr(_auth_users, "_resolve_enterprise_user_pg", stale_then_promote)
    r = _call("enterprise_user_op", code=CODE, action="update", user_id=tgt["id"], active=False)
    assert r.get("ok") is False and r["status"] == 400 and "last active built-in administrator" in r["error"], r
    assert users.get_user(tgt["id"])["active"] is True


def test_rg029_a_delete_reads_the_target_in_the_writing_transaction(enterprise_env, monkeypatch):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tgt = users.create_user("tess", "viewer", password=OPS_PW)
    _toggles(local_accounts=True)
    real = _auth_users._resolve_enterprise_user_pg

    def stale_then_promote(req, tx=None):
        rec = real(req, tx=tx)
        users.update_user(tgt["id"], role="administrator")
        users.update_user(boss["id"], role="viewer")
        return rec
    monkeypatch.setattr(_auth_users, "_resolve_enterprise_user_pg", stale_then_promote)
    r = _call("enterprise_user_op", code=CODE, action="delete", user_id=tgt["id"])
    assert r.get("ok") is False and r["status"] == 400, r
    assert users.get_user(tgt["id"]) is not None


# ---------------------------------------------------------------- RG-021: a password change needs a recent factor


def test_rg021_an_unsealed_client_session_changes_the_password_only_with_a_recent_factor(enterprise_env):
    """Before: the freshness rule covered sealed sessions only; a client session whose factor was an hour old
    changed the password with the current password alone."""
    from datetime import datetime, timedelta, timezone
    users.create_user("boss", "administrator", password=ADMIN_PW)
    alice = users.create_user("alice", "viewer", password=OPS_PW)
    secret, _ = enterprise_seal.root_factor(alice["id"])
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    tok, sess = enterprise_seal.mint_test_session(alice, kind="client", aal=2, amr=("pwd", "otp"), auth_time=old)
    assert sess["sealed"] is False

    def change(**extra):
        return _call("enterprise_change_password", tok, user_id=alice["id"], current_password=OPS_PW,
                     new_password=NEW_PW, **extra)

    r = change()
    assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "step_up_required", r
    r = change(step_up_proof={"code": "000000"})
    assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "step_up_required", r
    r = change(step_up_proof={"code": mfa.totp_code(secret)})
    assert r.get("ok") is True, r


def test_rg021_an_account_without_a_second_factor_and_a_fresh_one_are_unchanged(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    from datetime import datetime, timedelta, timezone
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    bob = users.create_user("bob", "viewer", password=OPS_PW)
    tok, _ = enterprise_seal.mint_test_session(bob, kind="client", aal=1, auth_time=old)
    r = _call("enterprise_change_password", tok, user_id=bob["id"], current_password=OPS_PW, new_password=NEW_PW)
    assert r.get("ok") is True, r
    carol = users.create_user("carol", "viewer", password=OPS_PW)
    enterprise_seal.root_factor(carol["id"])
    tok, _ = enterprise_seal.mint_test_session(carol, kind="client", aal=2, amr=("pwd", "otp"))
    r = _call("enterprise_change_password", tok, user_id=carol["id"], current_password=OPS_PW, new_password=NEW_PW)
    assert r.get("ok") is True, r


# ---------------------------------------------------------------- RG-017: redirect_uri at the exchange


def test_rg017_a_local_pkce_exchange_without_redirect_uri_is_refused_and_spends_the_code(enterprise_env):
    """Before: an exchange that named no redirect_uri skipped the comparison and minted a client session."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    verifier = "v" * 50
    challenge = enterprise_seal.s256_challenge(verifier)
    redirect = "http://127.0.0.1:5000/cb"
    r = _call("enterprise_pkce_create_local", tok, code_challenge=challenge, redirect_uri=redirect,
              client_type="android")
    assert r.get("ok") is True, r
    ex = _call("enterprise_pkce_exchange", code=r["code"], code_verifier=verifier, client_ip="127.0.0.1")
    assert ex.get("ok") is False and ex["status"] == 401 and ex.get("code") == "invalid_code", ex
    ex = _call("enterprise_pkce_exchange", code=r["code"], code_verifier=verifier, redirect_uri=redirect,
               client_ip="127.0.0.1")
    assert ex.get("ok") is False and ex["status"] == 401, ex                  # single use: spent above
    r = _call("enterprise_pkce_create_local", tok, code_challenge=challenge, redirect_uri=redirect,
              client_type="android")
    ex = _call("enterprise_pkce_exchange", code=r["code"], code_verifier=verifier, redirect_uri=redirect,
               client_ip="127.0.0.1")
    assert ex.get("ok") is True and ex.get("token"), ex


# ---------------------------------------------------------------- RG-032: a settings read error is Enterprise on


def test_rg032_an_unreadable_settings_file_counts_as_enterprise_on(enterprise_env, monkeypatch):
    """Before: a read error of the settings made the helper take the request as the base install's, and the setup
    code alone listed every account although multi-user login (fallback off) refuses it."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    assert _call("enterprise_user_op", code=CODE, action="list")["status"] == 401

    def unreadable():
        raise ValueError("config.xml: not well-formed")
    monkeypatch.setattr(config, "load", unreadable)
    assert helper_tx._enterprise_enabled() is True
    r = _call("enterprise_user_op", code=CODE, action="list")
    assert r.get("ok") is False and r["status"] == 401 and "users" not in r, r


# ---------------------------------------------------------------- RG-051: a read floor on the Hub lists


def test_rg051_below_the_manager_floor_a_session_lists_only_itself(enterprise_env):
    """Before: at manager floor 3 an aal-2 delegated session still listed every account of a non-admin-class
    role."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("peer", "viewer", password=OPS_PW)
    _multiuser()
    tok = _role_user("usersrw", {"enterprise.users": rbac.RW, "enterprise.toggles": rbac.RO}, "dana")
    names = lambda r: sorted(u["username"] for u in r["users"])  # noqa: E731
    r = _call("enterprise_user_op", tok, action="list")
    assert r.get("ok") is True and names(r) == ["dana", "peer"], r
    _set_sessions(manager_min_aal=3)
    r = _call("enterprise_user_op", tok, action="list")
    assert r.get("ok") is True and names(r) == ["dana"], r
    r = _call("enterprise_get", tok)
    assert r.get("ok") is True and names(r) == ["dana"], r


def test_rg051_the_builtin_administrator_below_the_admin_floor_sees_no_admin_level_rows(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("peer", "viewer", password=OPS_PW)
    _multiuser()
    rbac.create_role("logsrw", "Logs", sections={}, functions={"system.logs": rbac.RW})
    users.create_user("adm2", "logsrw", password=OPS_PW)
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    assert sorted(u["username"] for u in _call("enterprise_get", tok)["users"]) == ["adm2", "boss", "peer"]
    _set_sessions(admin_min_aal=3)
    got = sorted(u["username"] for u in _call("enterprise_get", tok)["users"])
    assert got == ["boss", "peer"], got


# ---------------------------------------------------------------- RG-054: the sign-out names no other session


def test_rg054_the_sign_out_takes_the_session_from_its_own_token_only(enterprise_env):
    """Before: the op compared two fields of the one request (`token` and `enterprise_session`); with no `token`
    the sign-out was refused 403."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = setup_helper.handle({"op": "session_unseal", "enterprise_session": tok})
    assert r.get("ok") is True, r
    assert sessions.validate_session(tok, touch=False)["sealed"] is False
    assert "token" not in setup_helper._SCHEMAS["session_unseal"]


# ---------------------------------------------------------------- RG-056: every refusal is an event with its user


def test_rg056_a_database_refusal_is_an_auth_denied_event(enterprise_env, monkeypatch):
    """Before: a store `PermissionDenied` was answered 403 with no event."""
    def refused(req):
        raise PermissionDenied("permission denied for function", sqlstate="42501")
    monkeypatch.setitem(setup_helper.OPS, "enterprise_sso_status", refused)
    r = setup_helper.handle({"op": "enterprise_sso_status", "client": "loopback"})
    assert r.get("ok") is False and r["status"] == 403, r
    got = [e for e in _events("auth.denied") if e["data"].get("path") == "enterprise_sso_status"]
    assert len(got) == 1, got


def test_rg056_a_step_up_refusal_names_the_user(enterprise_env, pg_role_conn):
    """Before: `_CALLER.clear()` ran before the step-up refusal, so its event named no user."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    _age(pg_role_conn, tok, 2000)
    r = _call("enterprise_role_op", tok, action="create", id="r4", name="R4", sections={"spools": 1})
    assert r.get("ok") is False and r.get("code") == "step_up_required", r
    got = [e for e in _events("auth.denied") if e["data"].get("path") == "enterprise_role_op"]
    assert got and got[-1]["data"].get("user") == "boss" and got[-1]["actor"]["name"] == "boss", got


def test_rg056_a_refusal_before_the_caller_is_resolved_still_names_the_user(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("viewonly", {"spools.inventory": rbac.RW}, "vic")
    r = _call("enterprise_role_op", tok, action="create", id="r5", name="R5", sections={"spools": 1})
    assert r.get("ok") is False and r["status"] == 403, r
    got = [e for e in _events("auth.denied") if e["data"].get("path") == "enterprise_role_op"]
    assert got and got[-1]["data"].get("user") == "vic", got


# ---------------------------------------------------------------- RG-031: delegated credential-returning creates


def _deleg_users() -> tuple[str, dict]:
    """A delegated administrator whose role covers viewer's, with enterprise.users RW."""
    rbac.create_role("delegu", "Delegated users", sections=dict(rbac.get_role("viewer")["sections"]),
                     functions={**rbac.BUILTIN_ROLES["viewer"]["functions"],
                                "enterprise.users": rbac.RW, "enterprise.toggles": rbac.RO})
    tok = _role_user("delegu", {}, "dana")
    return tok, users.get_by_username("dana")


def _days(sa: dict) -> float:
    return (sa["expires_at"] - sa["created_at"]) / 86400


def test_rg031_a_delegated_key_is_capped_at_the_delegated_maximum(enterprise_env, monkeypatch):
    """Before: one delegated seal made a key of 3650 days."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = _deleg_users()
    r = _call("enterprise_service_account_op", tok, action="create", name="k1", role="viewer", expires_in_days=3650)
    assert r.get("ok") is True, r
    assert abs(_days(r["service_account"]) - 90) < 0.01, r["service_account"]
    ev = [e for e in _events("enterprise.service_account_changed") if e["data"].get("target") == "k1"]
    assert ev and ev[-1]["data"].get("delegated") == "1", ev
    # the site's cap at the global maximum turns the control off
    real = ops_enterprise_secrets._pg_load_policy

    def with_cap(tx=None):
        pol = real(tx)
        pol["service_accounts"] = {"delegated_max_days": 3650}
        return pol
    monkeypatch.setattr(ops_enterprise_secrets, "_pg_load_policy", with_cap)
    r = _call("enterprise_service_account_op", tok, action="create", name="k2", role="viewer", expires_in_days=3650)
    assert r.get("ok") is True and abs(_days(r["service_account"]) - 3650) < 0.01, r


def test_rg031_the_builtin_administrator_keeps_the_global_cap(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_service_account_op", tok, action="create", name="k3", role="viewer", expires_in_days=3650)
    assert r.get("ok") is True and abs(_days(r["service_account"]) - 3650) < 0.01, r
    ev = [e for e in _events("enterprise.service_account_changed") if e["data"].get("target") == "k3"]
    assert ev and "delegated" not in ev[-1]["data"], ev


def test_rg031_a_delegated_account_create_must_change_its_password(enterprise_env):
    """Before: an account a delegated administrator made with a password kept it."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = _deleg_users()
    r = _call("enterprise_user_op", tok, action="create", username="newbie", password=NEW_PW, role="viewer")
    assert r.get("ok") is True, r
    assert users.get_by_username("newbie")["must_change_password"] is True
    ev = [e for e in _events("enterprise.user_changed") if e["data"].get("target") == "newbie"]
    assert ev and ev[-1]["data"].get("delegated") == "1", ev
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_user_op", boss_tok, action="create", username="plain", password=NEW_PW, role="viewer")
    assert r.get("ok") is True and users.get_by_username("plain")["must_change_password"] is False, r


# ---------------------------------------------------------------- RG-025 / RG-024 / RG-005: the Hub's LDAP pass


def _ldap_on() -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)


def _ldap_user(name: str, role: str) -> dict:
    u = users.upsert_external_user("ldap", f"uid={name},dc=example,dc=test", name, "viewer")
    if role != "viewer":
        users.update_user(u["id"], role=role)
    return users.get_user(u["id"])


def test_rg025_a_delegated_pass_refuses_outranking_accounts_its_own_and_administrators(enterprise_env):
    """Before: an enterprise.sso RW role deactivated an enterprise.users RW account; its own account and an
    administrator's were not checked for this caller (only the administrator's deactivation, in the scheduler)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _ldap_on()
    rbac.create_role("usersrw", "Users", sections={}, functions={"enterprise.users": rbac.RW})
    outranks = _ldap_user("ula", "usersrw")
    admin = _ldap_user("lea", "administrator")
    tok = _role_user("ssoops", {"enterprise.sso": rbac.RW}, "sso")
    me = users.get_by_username("sso")
    changes = [{"user_id": outranks["id"], "deactivate": True}, {"user_id": admin["id"], "reactivate": True},
               {"user_id": me["id"], "deactivate": True}]
    r = _call("enterprise_ldap_sync_op", tok, action="apply", changes=changes)
    assert r.get("ok") is True, r
    res = r["results"]
    assert res[outranks["id"]] == {"result": "refused", "role": "usersrw", "reason": "not_subset"}, res
    assert res[admin["id"]]["result"] == "admin_refused", res
    assert res[admin["id"]]["reason"] == "caller_not_administrator", res
    assert res[me["id"]]["result"] == "refused" and res[me["id"]]["reason"] == "own_account", res
    assert users.get_user(outranks["id"])["active"] is True
    ev = [e for e in _events("enterprise.user_changed") if e["data"].get("action") == "ldap_sync_refused"]
    assert sorted(e["data"]["reason"] for e in ev) == ["caller_not_administrator", "not_subset", "own_account"], ev
    assert all(e["actor"]["name"] == "sso" for e in ev), ev


def test_rg025_a_role_change_must_be_covered_old_and_new(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    rbac.create_role("usersrw", "Users", sections={}, functions={"enterprise.users": rbac.RW})
    pol["ldap"]["group_map"] = {"cn=admins": "usersrw"}
    policy.save_policy(pol)
    plain = _ldap_user("pat", "viewer")
    tok = _role_user("ssoops", {"enterprise.sso": rbac.RW}, "sso")
    r = _call("enterprise_ldap_sync_op", tok, action="apply", changes=[{"user_id": plain["id"], "groups": ["cn=admins"]}])
    assert r.get("ok") is True and r["results"][plain["id"]]["reason"] == "not_subset", r
    assert users.get_user(plain["id"])["role"] == "viewer"


def test_rg025_the_helper_hands_the_scheduler_the_caller_and_the_allowed_changes(enterprise_env, monkeypatch):
    """The scheduler side checks each change again with the caller's fields (`caller_role_id`, `caller_builtin`,
    `caller_user_id`); only the changes the helper did not refuse reach it."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _ldap_on()
    viewer = _ldap_user("vik", "viewer")
    admin = _ldap_user("lea", "administrator")
    # a role covering viewer's, with enterprise.sso RW
    rbac.create_role("ssoplus", "SSO plus", sections=dict(rbac.get_role("viewer")["sections"]),
                     functions={**rbac.BUILTIN_ROLES["viewer"]["functions"], "enterprise.sso": rbac.RW})
    tok = _role_user("ssoplus", {}, "sso")
    me = users.get_by_username("sso")
    seen = {}

    def fake_apply(pol, changes, **kw):
        seen.update(changes=list(changes), **kw)
        return {c["user_id"]: {"result": "deactivated", "role": ""} for c in changes}
    monkeypatch.setattr(scheduler, "apply_ldap_changes", fake_apply)
    r = _call("enterprise_ldap_sync_op", tok, action="apply",
              changes=[{"user_id": viewer["id"], "deactivate": True}, {"user_id": admin["id"], "deactivate": True}])
    assert r.get("ok") is True, r
    assert seen["changes"] == [{"user_id": viewer["id"], "deactivate": True}], seen
    assert seen["caller_builtin"] is False and seen["caller_role_id"] == "ssoplus", seen
    assert seen["caller_user_id"] == me["id"], seen
    assert r["results"][viewer["id"]]["result"] == "deactivated"


def test_rg005_the_accounts_the_helper_hands_the_pass_carry_scim_managed(enterprise_env):
    """Before: the account list had no `scim_managed`, so the pass could not leave a SCIM-managed role alone."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    _ldap_user("vik", "viewer")
    r = _call("enterprise_ldap_sync_op", code=CODE, action="accounts")
    assert r.get("ok") is True and r["accounts"], r
    assert all("scim_managed" in a for a in r["accounts"]), r


# ---------------------------------------------------------------- RG-006 (helper side): the pin and host files


def test_rg006_the_pin_names_every_file_the_restore_writes_under_etc():
    """Before: the pin showed only a count of files."""
    items = [backup.Item("etc/filament-kit", "", "root", 0o750, "root", "root"),
             backup.Item("etc/filament-kit", "config.xml", "file", 0o640, "root", "root"),
             backup.Item("etc/filament-kit", "enterprise", "dir", 0o750, "root", "root"),
             backup.Item("etc/filament-kit", "enterprise/saml_sp_cert.pem", "file", 0o640, "root", "root"),
             backup.Item("var/lib/filament-kit", "state.xml", "file", 0o640, "root", "root")]
    m = backup.Manifest(kit="0", api="1", host="", created="", source="", modules=[], units={}, items=items)
    got = ops_backup._pin_summary(m, "a" * 64)
    assert got["etc_files"] == ["config.xml", "enterprise/saml_sp_cert.pem"], got


def test_rg006_host_files_are_the_builtin_administrators_with_proof():
    req = {"name": "restore", "with_host_files": True}
    assert helper_access._enterprise_requires_admin("job", req) is True
    assert _access_floors._needs_fresh_proof("job", req) is True
    assert setup_helper.JOBS["restore_host_files"][-1] == "--with-host-files"
    assert setup_helper.JOBS["restore"] == ("restore", "--uploaded", "--yes")


def test_rg006_a_delegated_backups_role_cannot_ask_for_host_files(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("backupsrw", {"system.backups": rbac.RW}, "bea")
    r = _call("job", tok, code=CODE, name="restore", confirm="restore", sha256="0" * 64, with_host_files=True)
    assert r.get("ok") is False and r["status"] == 403 and "administrator" in r["error"], r
    r = _call("job", code=CODE, name="restore_host_files")
    assert r.get("ok") is False and r["status"] in (400, 401), r
