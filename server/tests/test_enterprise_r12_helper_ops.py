"""The root helper on the one authorization model: the password change keeps the factor time, the update jobs in the
recent-proof window, the Hub lists showing what a delegated administrator may manage, dropping every seal, the LDAP
sync's administrator deactivations, a factor revoke taking the sessions with it, admin-class subset roles for a
delegated administrator, "an active built-in administrator exists", the floors of writes on other accounts and of
connector approval."""
from __future__ import annotations

import hashlib

import enterprise_seal
import pytest

from spoolwarden import config, helper as setup_helper, pairing, setup_code
from spoolwarden.helper import _access_floors, _access_subset, _auth_scim, tx as helper_tx
from spoolwarden.enterprise import policy, rbac, scheduler, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos

CODE = "13572468"
ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"
_LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
             "base_dn": "dc=example,dc=test"}


@pytest.fixture
def enterprise_env(tmp_path, monkeypatch, pg_store):
    db_xml = config.paths().etc / "enterprise" / "database.xml"
    db_xml_bytes = db_xml.read_bytes() if db_xml.is_file() else None
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    if db_xml_bytes is not None:
        moved = config.paths().etc / "enterprise" / "database.xml"
        moved.parent.mkdir(parents=True, exist_ok=True)
        moved.write_bytes(db_xml_bytes)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    setup_code.write(CODE)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


def _multiuser(**extra) -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **extra})
    policy.save_policy(pol)


def _set_sessions(**values) -> None:
    pol = policy.load_policy()
    pol["sessions"].update(values)
    policy.save_policy(pol)


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({"op": op, "client": "loopback", **({"enterprise_session": tok} if tok else {}),
                                **fields})


def _age(pg_role_conn, tok: str, seconds: int) -> None:
    """The factor behind `tok` was verified `seconds` earlier than recorded."""
    h1 = hashlib.sha256(tok.encode("utf-8")).digest()
    with pg_role_conn("postgres") as conn:
        conn.execute("SET session_replication_role = replica")     # past the assurance guard trigger
        cur = conn.execute(
            "UPDATE auth.session SET auth_time = auth_time - make_interval(secs => %s) "
            "WHERE token_hash IN (%s, %s)",
            (seconds, h1, hashlib.sha256(h1).digest()),
        )
        assert cur.rowcount == 1
        conn.commit()


def _role_user(role_id: str, functions: dict, username: str) -> str:
    """A custom role, an account holding it, and that account's sealed Hub session."""
    if rbac.get_role(role_id) is None:
        rbac.create_role(role_id, role_id, sections={}, functions=functions)
    users.create_user(username, role_id, password=OPS_PW)
    tok, _ = enterprise_seal.seal_local_browser_session(username, OPS_PW)
    return tok


def _deleg() -> str:
    """A delegated administrator: enterprise.users and enterprise.roles RW, system.logs RW (admin-class), and the
    Hub's Enterprise page (enterprise.toggles RO)."""
    tok = _role_user("deleg", {"enterprise.users": rbac.RW, "enterprise.roles": rbac.RW, "system.logs": rbac.RW,
                               "enterprise.toggles": rbac.RO}, "dana")
    assert rbac.is_admin_role("deleg")
    return tok


def _logsrw() -> None:
    rbac.create_role("logsrw", "Logs", sections={}, functions={"system.logs": rbac.RW})
    assert rbac.is_admin_role("logsrw")


def _auth_time(tok: str):
    return sessions.validate_session(tok, touch=False)["auth_time"]


# ---------------------------------------------------------------- a password change and the factor time


def test_w01_a_password_change_keeps_the_factor_time_and_the_window_runs_on(enterprise_env, pg_role_conn):
    """Before: the kept session's auth_time moved to the change, so 600 s + 400 s later it was still fresh."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    _age(pg_role_conn, tok, 600)
    before = _auth_time(tok)
    sid = sessions.validate_session(tok, touch=False)["id"]
    r = _call("enterprise_change_password", tok, user_id=boss["id"], current_password=ADMIN_PW,
              new_password="Brand-new-passw0rd-88", keep_session_id=sid)
    assert r.get("ok") is True, r
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    assert _auth_time(tok) == before
    _age(pg_role_conn, tok, 400)
    r = _call("enterprise_role_op", tok, action="create", id="r1", name="R1", sections={"spools": 1})
    assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "step_up_required", r
    assert rbac.get_role("r1") is None


# ---------------------------------------------------------------- the update jobs and the recent-proof window


@pytest.mark.parametrize("name", ["update", "rollback"])
def test_w05_an_update_job_with_an_old_factor_needs_a_step_up(enterprise_env, pg_role_conn, monkeypatch, name):
    """Before: a sealed session of any age started the update or rollback job."""
    started: list[str] = []
    monkeypatch.setitem(setup_helper.OPS, "job", lambda req: started.append(req.get("name")) or {})
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("updater", {"system.updates": rbac.RW}, "upd")
    _age(pg_role_conn, tok, 1000)
    r = _call("job", tok, name=name)
    assert r.get("ok") is False and r.get("code") == "step_up_required", r
    assert started == []


# ---------------------------------------------------------------- the Hub lists


def test_w06_a_delegated_administrator_sees_its_managed_admin_class_peer_and_itself(enterprise_env):
    """Before: every admin-class row was hidden from a non-built-in caller, its own included."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _logsrw()
    peer = users.create_user("peer", "logsrw", password=OPS_PW)
    plain = users.create_user("plain", "viewer", password=OPS_PW)
    rbac.create_role("wider", "Wider", sections={}, functions={"system.backups": rbac.RW})
    wide = users.create_user("wide", "wider", password=OPS_PW)
    tok = _deleg()
    me = users.get_by_username("dana")["id"]
    for listed in (_call("enterprise_user_op", tok, action="list")["users"], _call("enterprise_get", tok)["users"]):
        ids = {u["id"] for u in listed}
        assert {peer["id"], me, plain["id"]} <= ids, listed
        assert boss["id"] not in ids and wide["id"] not in ids, listed


# ---------------------------------------------------------------- dropping every seal


def test_w09_dropping_every_seal_with_the_code_alone_is_refused(enterprise_env):
    """Before: under multi-user login with the fallback off, the setup code alone dropped every seal."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(setup_code_fallback=False)
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("session_seals_forget", all=True, code=CODE)
    assert r.get("ok") is False and r["status"] == 403, r
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    ops = _role_user("seals", {"enterprise.users": rbac.RW}, "sealer")
    r = _call("session_seals_forget", ops, all=True, code=CODE)
    assert r.get("ok") is False and r["status"] == 403, r
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    r = _call("session_seals_forget", tok, all=True, code=CODE)
    assert r.get("ok") is True, r
    assert sessions.validate_session(tok, touch=False)["sealed"] is False


# ---------------------------------------------------------------- the LDAP sync and the built-in administrator


def _ldap_admin() -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=lea,dc=example,dc=test", "lea", "viewer")
    users.update_user(u["id"], role="administrator")
    return u


def test_w10_a_delegated_ldap_sync_cannot_deactivate_a_federated_builtin_administrator(enterprise_env):
    """Before: the pass deactivated any LDAP account named in the request, the built-in administrator's included."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    lea = _ldap_admin()
    tok = _role_user("ssoops", {"enterprise.sso": rbac.RW}, "sso")
    r = _call("enterprise_ldap_sync_op", tok, action="apply", changes=[{"user_id": lea["id"], "deactivate": True}])
    assert r.get("ok") is True, r
    assert r["results"][lea["id"]]["result"] == "admin_refused", r
    assert users.get_user(lea["id"])["active"] is True
    assert users.get_user(lea["id"])["role"] == "administrator"


def test_w10_the_sync_never_deactivates_the_last_active_builtin_administrator(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    lea = _ldap_admin()
    boss_id = users.get_by_username("boss")["id"]
    with get_store("helper").write.helper() as tx:
        from spoolwarden.enterprise.store.repos import users as users_repo
        users_repo.update_user(tx, boss_id, active=False)
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "deactivate": True}])
    assert got[lea["id"]]["result"] == "admin_refused", got
    assert users.get_user(lea["id"])["active"] is True
    users.update_user(boss_id, active=True)
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "deactivate": True}])
    assert got[lea["id"]]["result"] == "deactivated", got


# ---------------------------------------------------------------- a factor revoke and the sessions


def test_w13_a_factor_revoke_ends_the_accounts_sessions_in_the_helper_op(enterprise_env):
    """Before: the helper op cleared the seals only; the sessions went in the engine's later step."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    peer = users.create_user("peer", "operator", password=OPS_PW)
    enterprise_seal.root_factor(peer["id"])
    peer_tok, _ = enterprise_seal.mint_test_session(peer, mfa_satisfied=True)
    with get_store("helper").read.helper() as rtx:
        cid = next(m.id for m in cred_repos.list_meta(rtx, peer["id"], state="active") if m.type == "totp")
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_factor_revoke", boss_tok, user_id=peer["id"], credential_id=cid)
    assert r.get("ok") is True and r.get("revoked") is True, r
    assert sessions.validate_session(peer_tok, touch=False) is None
    assert sessions.validate_session(boss_tok, touch=False) is not None


def test_w13_ones_own_factor_revoke_keeps_the_session_asking(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    other, _ = enterprise_seal.mint_test_session(boss, mfa_satisfied=True)
    with get_store("helper").read.helper() as rtx:
        cid = next(m.id for m in cred_repos.list_meta(rtx, boss["id"], state="active") if m.type == "totp")
    pol = policy.load_policy()
    pol["toggles"].update({"mfa_require_admins": False, "mfa_require_all_local": False})
    policy.save_policy(pol)
    r = _call("enterprise_factor_revoke", tok, credential_id=cid)
    assert r.get("ok") is True, r
    assert sessions.validate_session(tok, touch=False) is not None
    assert sessions.validate_session(other, touch=False) is None


# ---------------------------------------------------------------- admin-class subset roles


def test_rc2_a_delegated_administrator_hands_out_admin_class_subset_roles_never_administrator(enterprise_env):
    """Before: any admin-class role (system.logs RW, a subset of the caller's) was the built-in administrator's."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _logsrw()
    tok = _deleg()
    r = _call("enterprise_user_op", tok, action="create", username="lars", role="logsrw", password="Lars-long-pass-881")
    assert r.get("ok") is True, r
    assert users.get_by_username("lars")["role"] == "logsrw"
    r = _call("enterprise_user_op", tok, action="create", username="mal", role="administrator",
              password="Mal-long-pass-88123")
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.get_by_username("mal") is None
    r = _call("enterprise_user_op", tok, action="update", username="lars", role="administrator")
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.get_by_username("lars")["role"] == "logsrw"
    r = _call("enterprise_role_op", tok, action="create", id="logs2", name="Logs 2", functions={"system.logs": "RW"})
    assert r.get("ok") is True, r
    assert rbac.is_admin_role("logs2")
    r = _call("enterprise_role_op", tok, action="create", id="bkp", name="Backups",
              functions={"system.backups": "RW"})
    assert r.get("ok") is False and r["status"] == 403, r
    assert rbac.get_role("bkp") is None


def test_rc2_the_subset_check_names_the_administrator_role_only(monkeypatch):
    monkeypatch.setattr(_access_subset, "_pg_role_is_subset", lambda *_a, **_k: True)
    monkeypatch.setattr(_access_floors, "_pg_role_is_admin", lambda *_a, **_k: True)
    for op, req in (("enterprise_user_op", {"action": "create", "role": "administrator"}),
                    ("enterprise_service_account_op", {"action": "create", "role": "administrator"})):
        got = _access_subset._enterprise_subset_violation(op, req, "deleg")
        assert got and "administrator role" in got, (op, got)
    for op, req in (("enterprise_user_op", {"action": "create", "role": "logsrw"}),
                    ("enterprise_service_account_op", {"action": "create", "role": "logsrw"})):
        assert _access_subset._enterprise_subset_violation(op, req, "deleg") is None, (op, req)


# ---------------------------------------------------------------- an active built-in administrator exists


def test_rc5_a_custom_admin_class_role_alone_keeps_the_setup_code_fallback(enterprise_env):
    """Before: an active admin-class account (custom role) counted as an administrator and turned the fallback off."""
    _logsrw()
    users.create_user("logs", "logsrw", password=OPS_PW)
    toggles = {"setup_code_fallback": True, "admins_local_only": False, "multiuser_login": True}
    assert helper_tx._pg_setup_code_fallback_effective(toggles) is True
    users.create_user("boss", "administrator", password=ADMIN_PW)
    assert helper_tx._pg_setup_code_fallback_effective(toggles) is policy.SETUP_CODE_FALLBACK_AFTER_ADMIN


# ---------------------------------------------------------------- the floors of writes on other accounts and of connector approval


def test_w04_a_write_on_another_account_meets_the_admin_function_floor(enterprise_env):
    """Before: a non-admin-class target took only manager_min_aal, so a delegated aal-2 session reset it under
    admin_min_aal 3."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    rbac.create_role("logsro", "Logs read", sections={}, functions={"system.logs": rbac.RO})
    peer = users.create_user("peer", "logsro", password=OPS_PW)
    tok = _deleg()
    _set_sessions(admin_min_aal=3)
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-77")
    assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r.get("error", ""), r
    _set_sessions(admin_min_aal=2)
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-77")
    assert r.get("ok") is True, r


def test_w04_connector_approval_needs_the_admin_floor(enterprise_env):
    """Before: the approval session's assurance was not read; an aal-1 session of a devices.paired RW role approved.
    The web unit reads the approval session; the Hub's approver check holds it to admin_min_aal."""
    from spoolwarden.web import app as web_app
    web_role = policy.load_policy()["devices"]["web_role"]
    fns = {fn: lvl for fn, lvl in rbac.effective_permissions(web_role).items() if lvl}
    fns["devices.paired"] = rbac.RW
    rbac.create_role("paironly", "Pair only", sections={}, functions=fns)
    pairer = users.create_user("pw1", "paironly", password=OPS_PW)
    _set_sessions(admin_min_aal=2)
    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    s1, s2 = web_app._approval_session_status(tok1), web_app._approval_session_status(tok2)
    assert (s1[0], s2[0]) == (True, True)
    check = _auth_scim._enterprise_approver_check
    assert check({"user_id": pairer["id"], "token": tok1}) == {"approver": False}
    assert check({"user_id": pairer["id"], "token": tok2}) == {"approver": True}
