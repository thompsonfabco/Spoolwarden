"""The root helper's recent-proof window and its one meaning of "administrator", the setup-code grant, seal and seed
bindings, service-account lifetimes on the helper path, break-glass as an overlay (and refused with Enterprise off),
master key rotation that commits before it replaces the key file, and root's writes in the PostgreSQL config folder
that postgres owns (descriptors only: no link followed, no mode or owner set by path)."""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import stat
import time
from pathlib import Path

import enterprise_seal
import pytest

from spoolwarden import cli, config, pairing, safe_fs, setup_code, helper as setup_helper
from spoolwarden.cli import cmd_enterprise, enterprise_ops
from spoolwarden.helper import _access_floors, _auth_crypto, _auth_scim, access as helper_access, server as helper_server, tx as helper_tx
from spoolwarden.enterprise import mfa, policy, rbac, root_mfa, secrets_store, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos

CODE = "13572468"
ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"

POSIX = pytest.mark.skipif(not safe_fs.supported(), reason="descriptor-based writes are POSIX only")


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


def _set_window(seconds: int) -> None:
    pol = policy.load_policy()
    pol["sessions"]["root_op_max_age_s"] = seconds
    policy.save_policy(pol)


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({"op": op, "client": "loopback", **({"enterprise_session": tok} if tok else {}),
                                **fields})


def _age(pg_role_conn, tok: str, seconds: int) -> None:
    """The factor behind `tok` was verified `seconds` ago (what the clock does to a session left open)."""
    h1 = hashlib.sha256(tok.encode("utf-8")).digest()
    with pg_role_conn("postgres") as conn:
        conn.execute("SET session_replication_role = replica")     # past the assurance guard trigger
        cur = conn.execute(
            "UPDATE auth.session SET auth_time = auth_time - make_interval(secs => %s) "
            "WHERE token_hash IN (%s, %s)",                         # the stored hash: sha256 once, or of h1
            (seconds, h1, hashlib.sha256(h1).digest()),
        )
        assert cur.rowcount == 1
        conn.commit()


def _sealed_admin() -> tuple[str, dict]:
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    return tok, boss


def _totp(user_id: str) -> str:
    secret, _codes = enterprise_seal.root_factor(user_id)
    return mfa.totp_code(secret)


# ---------------------------------------------------------------- a sealed session is not a fresh proof


def test_sealed_token_alone_is_refused_once_its_factor_is_older_than_the_window(enterprise_env, pg_role_conn):
    """The reviewer's proof (a relayed sealed cookie creates an administrator) with the factor 1,000 s old: 403
    step_up_required and nothing made; after a step-up at the helper the same request goes through."""
    tok, boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    r = _call("enterprise_user_op", tok, action="create", username="evil", role="administrator",
              password="Evil-long-pass-1234")
    assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "step_up_required", r
    assert r.get("max_age_s") == 900 and r.get("options"), r
    assert users.get_by_username("evil") is None

    up = _call("enterprise_factor_step_up", tok, provider="totp", proof={"code": _totp(boss["id"])})
    assert up.get("ok") is True, up
    r = _call("enterprise_user_op", tok, action="create", username="evil", role="administrator",
              password="Evil-long-pass-1234")
    assert r.get("ok") is True, r
    assert (users.get_by_username("evil") or {}).get("role") == "administrator"


def test_a_seal_renewal_does_not_refresh_the_proof_but_the_setup_code_in_the_request_does(enterprise_env,
                                                                                           pg_role_conn):
    tok, _boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    assert _call("enterprise_get", tok).get("ok") is True             # a read renews the seal ...
    r = _call("enterprise_role_op", tok, action="create", id="r1", name="R1", sections={"spools": 1})
    assert r.get("code") == "step_up_required", r                    # ... and is no proof
    r = _call("enterprise_role_op", tok, action="create", id="r1", name="R1", sections={"spools": 1}, code=CODE)
    assert r.get("ok") is True, r


def test_the_window_is_one_policy_key_and_zero_turns_it_off(enterprise_env, pg_role_conn):
    tok, _boss = _sealed_admin()
    assert policy.load_policy()["sessions"]["root_op_max_age_s"] == 900
    _set_window(policy.ROOT_OP_MAX_AGE_LIMIT_S)
    assert policy.load_policy()["sessions"]["root_op_max_age_s"] == policy.ROOT_OP_MAX_AGE_LIMIT_S
    _set_window(0)
    _age(pg_role_conn, tok, 10 ** 6)
    r = _call("enterprise_role_op", tok, action="create", id="r2", name="R2", sections={"spools": 1})
    assert r.get("ok") is True, r


@pytest.mark.parametrize("bad", [-1, 1.5, True, "abc", "-5", policy.ROOT_OP_MAX_AGE_LIMIT_S + 1, None])
def test_a_bad_window_is_refused_at_save_and_never_turns_the_check_off(enterprise_env, pg_role_conn, bad):
    """Only an explicit 0 turns the check off: -1 (which clamping stored as 0) and any other bad value is refused."""
    tok, _boss = _sealed_admin()
    with pytest.raises(policy.PolicyError):
        _set_window(bad)
    assert policy.load_policy()["sessions"]["root_op_max_age_s"] == 900
    r = _call("enterprise_policy_set", tok, sessions={"root_op_max_age_s": bad})
    assert r.get("ok") is False and r["status"] == 400 and r.get("field") == "sessions", r
    assert policy.load_policy()["sessions"]["root_op_max_age_s"] == 900
    _age(pg_role_conn, tok, 1000)
    assert _call("enterprise_role_op", tok, action="create", id="r3", name="R3",
                 sections={"spools": 1}).get("code") == "step_up_required"


def test_a_stale_seal_and_the_current_password_do_not_change_the_password(enterprise_env, pg_role_conn):
    tok, boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    r = _call("enterprise_change_password", tok, user_id=boss["id"], current_password=ADMIN_PW,
              new_password="Brand-new-passw0rd-88")
    assert r.get("ok") is False and r.get("code") == "step_up_required", r
    assert _call("enterprise_factor_step_up", tok, provider="totp", proof={"code": _totp(boss["id"])}).get("ok")
    r = _call("enterprise_change_password", tok, user_id=boss["id"], current_password=ADMIN_PW,
              new_password="Brand-new-passw0rd-88")
    assert r.get("ok") is True, r


@pytest.mark.parametrize("op", ["local_intake_token_remove", "station_pairing"])
def test_device_credential_ops_need_a_fresh_proof(enterprise_env, pg_role_conn, op):
    tok, _boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    r = _call(op, tok)
    assert r.get("ok") is False and r.get("code") == "step_up_required", r


def test_the_session_factor_time_is_the_factor_check_not_the_mint(enterprise_env, pg_role_conn):
    """auth_time comes from the helper's sign-in proof (when it checked the factor), not from when the session was
    minted: a proof checked 200 s before the mint gives a session already 200 s old."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pending_ref = secrets.token_urlsafe(24)
    r = _call("enterprise_factor_verify", pending_ref=pending_ref, provider="password", username="boss",
              proof={"password": ADMIN_PW}, client_ip="127.0.0.1")
    assert r.get("ok"), r
    enterprise_seal.second_step(boss["id"], pending_ref=pending_ref)
    with pg_role_conn("postgres") as conn:
        conn.execute("UPDATE auth.signin_proof SET created_at = created_at - make_interval(secs => 200) "
                     "WHERE user_id = %s", (boss["id"],))
        conn.commit()
    minted = _call("enterprise_session_create_local", pending_ref=pending_ref, kind="browser", client_type="hub",
                   client_ip="127.0.0.1", user_agent="pytest")
    assert minted.get("ok") and minted.get("sealed") is True, minted
    assert time.time() - minted["auth_time"] >= 199
    _set_window(100)
    r = _call("enterprise_role_op", minted["token"], action="create", id="r4", name="R4", sections={"spools": 1})
    assert r.get("code") == "step_up_required", r


def test_the_hub_page_passes_the_step_up_options_on(enterprise_env):
    import anyio
    from spoolwarden import setup_page
    reply = {"ok": False, "status": 403, "error": "step_up_required", "code": "step_up_required",
             "options": [{"provider_id": "recovery", "prompt_key": "ent_auth_provider_recovery_prompt"}],
             "max_age_s": 900, "required_aal": 2, "pending_ref": ""}
    page = setup_page.SetupPage(helper=lambda req: dict(reply), hosts=lambda: {"hub"})
    with pytest.raises(setup_page.Refused) as got:
        anyio.run(page._helper, {"op": "enterprise_role_op"})
    assert got.value.status == 403
    assert got.value.extra.get("options") == reply["options"] and got.value.extra.get("max_age_s") == 900
    assert got.value.extra.get("code") == "step_up_required"


def test_reads_need_no_fresh_proof(enterprise_env, pg_role_conn):
    tok, _boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    assert _call("enterprise_user_op", tok, action="list").get("ok") is True
    assert _call("enterprise_service_account_op", tok, action="list").get("ok") is True


def test_removing_ones_own_second_factor_needs_a_fresh_factor(enterprise_env, pg_role_conn):
    """A sealed session alone (relayed by the service) does not strip its owner's MFA; a password does not stand in
    for the factor being removed; a code of that factor in the request, or a fresh session factor, does."""
    tok, boss = _sealed_admin()
    with get_store("helper").read.helper() as rtx:
        totp_id = next(m.id for m in cred_repos.list_meta(rtx, boss["id"], state="active") if m.type == "totp")
    _age(pg_role_conn, tok, 1000)
    r = _call("enterprise_factor_revoke", tok, credential_id=totp_id)
    assert r.get("ok") is False and r.get("code") == "step_up_required", r
    r = _call("enterprise_factor_revoke", tok, credential_id=totp_id, step_up_proof={"password": ADMIN_PW})
    assert r.get("ok") is False and r.get("code") == "step_up_required", r
    with get_store("helper").read.helper() as rtx:
        assert any(m.id == totp_id for m in cred_repos.list_meta(rtx, boss["id"], state="active"))
    r = _call("enterprise_factor_revoke", tok, credential_id=totp_id, step_up_proof={"code": _totp(boss["id"])})
    assert r.get("ok") is True and r.get("revoked") is True, r


# ---------------------------------------------------------------- switching Enterprise off; one "administrator"


def _role_user(role_id: str, functions: dict, username: str) -> str:
    rbac.create_role(role_id, role_id, sections={}, functions=functions)
    users.create_user(username, role_id, password=OPS_PW)
    tok, _ = enterprise_seal.seal_local_browser_session(username, OPS_PW)
    return tok


def _itops() -> str:
    """A custom role with system.features RW and nothing else: admin-class by rbac's rule."""
    tok = _role_user("itops", {"system.features": rbac.RW}, "ops")
    assert rbac.is_admin_role("itops")
    return tok


def test_a_custom_system_role_cannot_switch_enterprise_off(enterprise_env):
    """The reviewer's test: a custom system-RW role (admin-class) with a fresh sealed session. Switching Enterprise
    off is the built-in administrator's, so it gets 403 and the module stays on."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _itops()
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("ok") is False and r["status"] == 403, r
    assert config.load()["modules"]["enterprise"] is True
    assert _access_floors._drops_enterprise("module", {"name": "enterprise", "on": False}) is True
    assert _access_floors._drops_enterprise("module", {"name": "enterprise", "on": True}) is False
    assert helper_access._enterprise_requires_admin("module", {"name": "enterprise", "on": False}) is True
    assert _access_floors._needs_fresh_proof("module", {"name": "enterprise", "on": False}) is True


def test_a_role_that_is_not_admin_class_cannot_switch_enterprise_off(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("viewerplus", {"spools.inventory": rbac.RW}, "vp")
    assert not rbac.is_admin_role("viewerplus")
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("ok") is False and r["status"] == 403, r
    assert config.load()["modules"]["enterprise"] is True


def test_an_administrator_switching_enterprise_off_needs_a_fresh_proof(enterprise_env, pg_role_conn):
    tok, _boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("code") == "step_up_required", r
    assert config.load()["modules"]["enterprise"] is True


def test_admin_class_grants_nothing_only_the_builtin_administrator_does(enterprise_env):
    """Two predicates: admin-class marks who gets the stronger protections; only the built-in administrator is let
    through the administrator gates (security-critical secrets, break-glass ops with a session, the approver
    check)."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(setup_code_fallback=False)
    secops = _role_user("secops", {"enterprise.sso": rbac.RW}, "sec")
    assert rbac.is_admin_role("secops") and not helper_tx._is_builtin_administrator("secops")
    r = _call("enterprise_secret_set", secops, name="siem_webhook_secret", value="whsec-x")
    assert r.get("ok") is False and r["status"] == 403, r
    assert _call("trust_list", secops, code=CODE)["status"] == 401
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    assert _call("trust_list", boss_tok, code=CODE).get("ok") is True
    assert _auth_scim._enterprise_approver_check(_recheck(users.get_by_username("sec")["id"])) == {"approver": False}
    assert _auth_scim._enterprise_approver_check(_recheck(boss["id"])) == {"approver": True}


def _recheck(user_id: str) -> dict:
    """A grant's re-check of an approval `user_id` made: it carries the helper's stamp of that approval."""
    return {"user_id": user_id, "recheck": True, "approved_at": 1.0,
            "approval": _auth_scim._approval_stamp(user_id, 1.0)}


def _all_system_and_enterprise_rw() -> dict:
    return {fn: rbac.RW for fns in rbac.SECTIONS.values() for fn in fns
            if fn.startswith("system.") or fn.startswith("enterprise.")}


def _pin_restore(monkeypatch, *, enterprise_dump: bool) -> str:
    """A pinned upload in the root-only backups folder and its hash, with a checked manifest that does (or does not)
    carry the Enterprise dump. The manifest reader is stood in for: building a real dump needs pg_dump."""
    from types import SimpleNamespace
    from spoolwarden import backup
    p = backup.pending()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"PK\x05\x06" + secrets.token_bytes(32))
    for mod in (backup, backup.restore_flow):
        monkeypatch.setattr(mod, "verify",
                        lambda path: SimpleNamespace(enterprise_db=object() if enterprise_dump else None))
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _restore(tok: str, sha: str) -> None:
    helper_access._access({"op": "job", "name": "restore", "enterprise_session": tok, "code": CODE, "sha256": sha,
                          "client": "loopback"})


def test_a_backups_rw_role_may_restore_only_a_zip_without_an_enterprise_dump(enterprise_env, monkeypatch):
    rbac.create_role("backupop", "Backup operator", {}, {"system.backups": rbac.RW})
    assert rbac.is_admin_role("backupop")
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("ops", "backupop", password=OPS_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("ops", OPS_PW)
    sha = _pin_restore(monkeypatch, enterprise_dump=True)
    with pytest.raises(setup_helper.Refused) as e:
        _restore(tok, sha)
    assert e.value.status == 403
    # the zip without a dump that keeps Enterprise is allowed: test_a_restore_that_leaves_enterprise_off_... (real zips)
    with pytest.raises(setup_helper.Refused):                 # a hash that is not the pinned upload's: fail closed
        _restore(tok, "0" * 64)


def test_the_builtin_administrator_with_the_setup_code_may_restore_an_enterprise_dump(enterprise_env, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    sha = _pin_restore(monkeypatch, enterprise_dump=True)
    assert _restore(tok, sha) is None


def test_a_role_with_every_system_and_enterprise_rw_is_no_builtin_administrator(enterprise_env, monkeypatch):
    """RW on every system.* and enterprise.* function: refused module off, multiuser_login off and an Enterprise
    restore (fresh seal, so the refusal is the predicate, not the window)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("allsys", _all_system_and_enterprise_rw(), "all")
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("ok") is False and r["status"] == 403, r
    assert config.load()["modules"]["enterprise"] is True
    r = _call("enterprise_policy_set", tok, toggles={"multiuser_login": False})
    assert r.get("ok") is False and r["status"] == 403, r
    assert policy.get_toggles()["multiuser_login"] is True
    sha = _pin_restore(monkeypatch, enterprise_dump=True)
    with pytest.raises(setup_helper.Refused) as e:
        _restore(tok, sha)
    assert e.value.status == 403


def test_that_role_still_gets_the_administrator_protections(enterprise_env):
    """Admin-class keeps its one job: the same role counts as an administrator for the stronger protections."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("allsys", "allsys", sections={}, functions=_all_system_and_enterprise_rw())
    assert rbac.is_admin_role("allsys")
    rec = rbac.get_role("allsys")
    assert bool(getattr(rec, "admin_class", None) if not isinstance(rec, dict) else rec.get("admin_class"))
    with pytest.raises(policy.PolicyError, match="admins_local_only"):         # admins_local_only treatment
        policy.validate_policy_change(
            {"toggles": {"admins_local_only": True}},
            [{"username": "boss", "role": "administrator", "active": True, "source": "local"},
             {"username": "dirsys", "role": "allsys", "active": True, "source": "ldap"}],
        )


def test_no_authorization_branch_in_the_helper_asks_admin_class():
    """Static: in setup_helper.py nothing calls rbac.is_admin_role, and in the functions that decide access no
    condition (nor a returned decision) reads admin_class, rbac.is_admin_permissions or _pg_role_is_admin, and no
    admin-class predicate is ever asked of the caller's own role. Only `_is_builtin_administrator` and the RBAC check
    grant access."""
    import ast
    trees = [ast.parse(p.read_text(encoding="utf-8")) for p in sorted(Path(helper_server.__file__).parent.glob("*.py"))]
    admin_class_names = {"is_admin_role", "is_admin_permissions", "_pg_role_is_admin", "admin_class",
                         "role_admin_class", "_is_administrator"}

    def names_in(node) -> set[str]:
        out = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                out.add(sub.id)
            elif isinstance(sub, ast.Attribute):
                out.add(sub.attr)
        return out

    all_names = set().union(*(names_in(t) for t in trees))
    assert "is_admin_role" not in all_names
    assert "_is_administrator" not in all_names
    gates = {"_access", "_admin_session", "_enterprise_requires_admin", "_code_grant_admin_level",
             "_enterprise_approver_check", "_caller_hides_admin_records", "_check", "_fresh_or_code"}
    funcs = {n.name: n for t in trees for n in ast.walk(t) if isinstance(n, ast.FunctionDef)}
    assert gates <= set(funcs), gates - set(funcs)
    for name in gates:
        for node in ast.walk(funcs[name]):
            conds = []
            if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Assert)):
                conds.append(node.test)
            elif isinstance(node, ast.Return) and node.value is not None:
                conds.append(node.value)
            for cond in conds:
                hit = names_in(cond) & admin_class_names
                assert not hit, f"{name}: a decision reads {sorted(hit)} (line {cond.lineno})"
    # the caller's own role is never asked an admin-class question anywhere in the helper
    caller_names = {"caller_role", "_CALLER"}
    for t in trees:
        for node in ast.walk(t):
            if isinstance(node, ast.Call):
                fn = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if fn in admin_class_names:
                    for arg in node.args:
                        assert not (names_in(arg) & caller_names), f"admin-class asked of the caller (line {node.lineno})"
                        assert not (isinstance(arg, ast.Attribute) and arg.attr == "role_id"
                                    and isinstance(arg.value, ast.Name) and arg.value.id == "row"), node.lineno


# ---------------------------------------------------------------- the two op lists: built-in administrator or delegated

# (op, request) for every operation named as the built-in administrator's
_BUILTIN_LIST = [
    ("job", {"name": "restore"}),                                   # with no readable pinned dump: fail closed
    ("module", {"name": "enterprise", "on": False}),
    ("enterprise_policy_set", {"toggles": {"multiuser_login": False}}),
    ("enterprise_policy_set", {"sessions": {"browser_idle_s": 600}}),
    ("enterprise_secret_set", {"name": "scim_token", "value": "x"}),   # the SCIM token rotation
    ("enterprise_secret_set", {"name": "ldap_bind_pw", "value": "x"}),
    ("enterprise_saml_sp_key", {}),
    ("cert_upload", {}), ("cert_ca_bundle", {}), ("cert_csr", {}), ("cert_renew_self", {}), ("cert_acme_renew", {}),
    ("key_set", {}), ("key_remove", {}), ("passphrase_set", {}),
    ("restore_pin", {}), ("restore_password", {}), ("restore_forget", {}),
    ("backup_password_set", {}), ("backup_password_remove", {}), ("backup_open", {}),
    ("trust_add", {}), ("setup_code_new", {}), ("setup_code_use", {}), ("trust_enabled", {}), ("trust_revoke", {}), ("trust_revoke_all", {}),
    ("enterprise_ldap_claim", {}),
    ("session_seals_drop", {"all": True}), ("enterprise_sessions_revoke_all", {}),
    ("enterprise_user_op", {"action": "create", "role": "administrator"}),
    ("enterprise_user_op", {"action": "update", "role": "administrator"}),
    ("enterprise_role_op", {"action": "update", "id": "administrator"}),
    ("enterprise_role_op", {"action": "delete", "id": "administrator"}),
    ("enterprise_service_account_op", {"action": "create", "role": "administrator"}),
]

# (op, request) for the delegated list: plain RBAC, the subset rules and the recent-proof window
_DELEGATED_LIST = [
    ("enterprise_user_op", {"action": "create", "role": "viewer"}),
    ("enterprise_user_op", {"action": "update", "role": "operator"}),
    ("enterprise_role_op", {"action": "create", "id": "custom-x"}),
    ("enterprise_service_account_op", {"action": "create", "role": "viewer"}),
    ("enterprise_mfa_reset", {}),
    ("enterprise_enrol_code_issue", {}),
    ("session_seals_drop", {"session_ids": ["s1"]}),
    ("enterprise_ldap_sync_op", {"action": "apply"}),
]


def _builtin_gate(op: str, req: dict) -> bool:
    """The predicate an op is held to: the built-in administrator (break-glass class, or `_enterprise_requires_admin`)."""
    return op in helper_access._BREAK_GLASS_OPS or helper_access._enterprise_requires_admin(op, req)


def test_every_op_on_the_builtin_administrator_list_uses_that_predicate(enterprise_env):
    _multiuser()
    for op, req in _BUILTIN_LIST:
        assert _builtin_gate(op, dict(req)), (op, req)
        # and the fresh proof, or the code (break-glass and code-always ops always take the code)
        assert (_access_floors._needs_fresh_proof(op, dict(req)) or op in helper_access._BREAK_GLASS_OPS
                or op in helper_access._CODE_ALWAYS_OPS or op == "job"), (op, req)


def test_every_op_on_the_delegated_list_is_plain_rbac_with_the_window(enterprise_env):
    _multiuser()
    for op, req in _DELEGATED_LIST:
        assert not _builtin_gate(op, dict(req)), (op, req)
        assert op in _access_floors._ENTERPRISE_OP_PERMS, op                       # an RBAC function decides
        assert _access_floors._needs_fresh_proof(op, dict(req)), (op, req)        # and the window
    assert _access_floors._ENTERPRISE_OP_PERMS["enterprise_ldap_sync_op"] == ("enterprise.sso", _auth_scim._RW)
    assert "enterprise_factor_revoke" in _access_floors._FRESH_PROOF_OPS                 # other users' factors: RBAC
    noncritical = [k for k in policy.TOGGLE_KEYS if k not in helper_access._SECURITY_CRITICAL_TOGGLES]
    for key in noncritical:
        cur = bool(policy.get_toggles().get(key))
        assert not _builtin_gate("enterprise_policy_set", {"toggles": {key: not cur}}), key


def test_a_role_with_every_permission_cannot_hand_out_the_administrator_role(enterprise_env):
    """The subset route: a custom role holding every permission passes the subset rule against `administrator`;
    creating an account with, assigning, or editing the built-in administrator role is still refused."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    every = {fn: rbac.RW for fns in rbac.SECTIONS.values() for fn in fns}
    tok = _role_user("everything", every, "ev")
    assert helper_tx._pg_role_is_subset("administrator", "everything")
    r = _call("enterprise_user_op", tok, action="create", username="mallory", role="administrator",
              password="Mallory-long-pass-1234")
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.get_by_username("mallory") is None
    users.create_user("victim", "viewer", password=OPS_PW)
    r = _call("enterprise_user_op", tok, action="update", username="victim", role="administrator")
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.get_by_username("victim")["role"] == "viewer"
    r = _call("enterprise_role_op", tok, action="update", id="administrator", sections={"spools": 0})
    assert r.get("ok") is False and r["status"] == 403, r
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_user_op", boss_tok, action="update", username="victim", role="administrator")
    assert r.get("ok") is True, r


def test_connector_approval_is_devices_paired_rw_and_the_subset_of_the_web_role(enterprise_env):
    """Connector approval: plain RBAC (devices.paired RW) and the approver holds every permission of the web unit's
    device role; the built-in administrator is not required, and admin-class alone is not enough."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web_role = policy.load_policy()["devices"]["web_role"]
    web_perms = dict(rbac.effective_permissions(web_role))
    approver_fns = {fn: lvl for fn, lvl in web_perms.items() if lvl}
    approver_fns["devices.paired"] = rbac.RW
    rbac.create_role("pairer", "Pairer", sections={}, functions=approver_fns)
    rbac.create_role("paironly", "Pair only", sections={}, functions={"devices.paired": rbac.RW})
    rbac.create_role("ssoadmin", "SSO admin", sections={}, functions={"enterprise.sso": rbac.RW})
    ids = {}
    for name, role in (("p1", "pairer"), ("p2", "paironly"), ("p3", "ssoadmin"), ("p4", "viewer")):
        ids[name] = users.create_user(name, role, password=OPS_PW)["id"]
    def check(req: dict) -> dict:
        return _auth_scim._enterprise_approver_check(_recheck(req["user_id"]))
    assert check({"user_id": ids["p1"]}) == {"approver": True}                  # devices.paired RW + subset
    if any(lvl for fn, lvl in web_perms.items() if fn != "devices.paired"):
        assert check({"user_id": ids["p2"]}) == {"approver": False}             # lacks the web role's permissions
    assert rbac.is_admin_role("ssoadmin") and check({"user_id": ids["p3"]}) == {"approver": False}
    assert check({"user_id": ids["p4"]}) == {"approver": False}
    assert check({"user_id": users.get_by_username("boss")["id"]}) == {"approver": True}


def test_the_web_unit_reads_the_approval_as_devices_paired_rw(enterprise_env):
    from spoolwarden.web import app as web_app
    rbac.create_role("paironly", "Pair only", sections={}, functions={"devices.paired": rbac.RW})
    pairer = users.create_user("pw1", "paironly", password=OPS_PW)
    viewer = users.create_user("pw2", "viewer", password=OPS_PW)
    tok_p, _ = enterprise_seal.mint_test_session(pairer)
    tok_v, _ = enterprise_seal.mint_test_session(viewer)
    assert web_app._approval_session_status(tok_p)[0] is True
    assert web_app._approval_session_status(tok_v)[0] is False


# ---------------------------------------------------------------- the last built-in administrator


def test_the_last_builtin_administrator_cannot_be_demoted_disabled_or_deleted(enterprise_env):
    """An admin-class custom role in use (system.logs RW only) no longer counts: the last active built-in
    administrator stays, so the built-in-only ops keep an account that can run them."""
    # nobody changes their own account here (own changes are self-service), so the route that reaches the last built-in
    # administrator is the setup code (multi-user login off: the code is the login)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("logs", "operator", password=OPS_PW)
    rbac.create_role("logsrw", "Logs", sections={}, functions={"system.logs": rbac.RW})
    users.create_user("logs2", "logsrw", password=OPS_PW)
    assert rbac.is_admin_role("logsrw")
    for change in ({"role": "operator"}, {"active": False}):
        r = _call("enterprise_user_op", action="update", user_id=boss["id"], code=CODE, **change)
        assert r.get("ok") is False and r["status"] == 400 and "built-in administrator" in r.get("error", ""), r
    r = _call("enterprise_user_op", action="delete", user_id=boss["id"], code=CODE)
    assert r.get("ok") is False and r["status"] == 400, r
    assert users.get_by_username("boss")["role"] == "administrator"
    # with a second built-in administrator, one of them may go
    second = users.create_user("boss2", "administrator", password=ADMIN_PW)
    r = _call("enterprise_user_op", action="update", user_id=second["id"], role="operator", code=CODE)
    assert r.get("ok") is True, r


def test_the_root_command_line_still_recovers_a_hub_with_no_builtin_administrator(enterprise_env, monkeypatch,
                                                                                    capsys):
    from spoolwarden.enterprise.store.repos import users as users_repo
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("logs", "operator", password=OPS_PW)
    with get_store("helper").write.helper() as tx:                 # however it happened (an older build, SQL)
        users_repo.update_user(tx, boss["id"], role_id="operator")
    with get_store("helper").read.helper() as rtx:
        assert users_repo.count_active_admins(rtx, builtin_only=True) == 0
    monkeypatch.setattr(enterprise_ops, "_ask_new_password", lambda *a, **k: "Saviour-long-pass-2026")
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "create-admin", "rescue"])
    assert rc == 0, err
    assert users.get_by_username("rescue")["role"] == "administrator"
    with get_store("helper").read.helper() as rtx:
        assert users_repo.count_active_admins(rtx, builtin_only=True) == 1


# ---------------------------------------------------------------- a restore whose result drops Enterprise

BACKUP_PW = "Backup-pass-long-991"


def _real_zip(enterprise_env, monkeypatch, *, keeps_enterprise: bool, encrypted: bool) -> Path:
    """A real backup zip made by backup.create, whose settings do (or do not) keep the Enterprise module. No
    Enterprise dump is written (building one needs pg_dump): these are the no-dump zips the gate must still read."""
    from spoolwarden import backup
    from test_backup import native_inventory
    native_inventory(enterprise_env, monkeypatch)
    monkeypatch.setattr(backup.archive, "_enterprise_dump", lambda w, scratch: None)
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    here = config.load()
    config.save({**here, "modules": {"server": True, **({"enterprise": True} if keeps_enterprise else {})}})
    out_dir = enterprise_env / ("zips-enc" if encrypted else "zips")
    z = backup.create(out_dir, password=BACKUP_PW if (encrypted or keeps_enterprise) else None)
    config.save(here)
    if keeps_enterprise and not encrypted:                          # a plain copy of the same backup
        from spoolwarden import backup_io as bio
        plain = out_dir / "plain.zip"
        bio.decrypt_file(z, plain, BACKUP_PW)
        z = plain
    return z


def _pin_real(zip_path: Path, *, encrypted: bool) -> str:
    from spoolwarden import backup
    p = backup.pending()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(zip_path.read_bytes())
    if encrypted:
        backup._write_pending_password(BACKUP_PW)
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_restore_that_leaves_enterprise_off_is_the_builtin_administrators(enterprise_env, monkeypatch, encrypted):
    """The second refute's run: a no-dump zip whose settings leave Enterprise out, on an Enterprise-on Hub, with only
    system.backups RW and the setup code. The restore would replace the settings and run `modules apply`, switching
    Enterprise off, so it is refused; a no-dump zip that keeps Enterprise is the backups role's."""
    rbac.create_role("backupop", "Backup operator", {}, {"system.backups": rbac.RW})
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("ops", "backupop", password=OPS_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("ops", OPS_PW)
    drops = _real_zip(enterprise_env, monkeypatch, keeps_enterprise=False, encrypted=encrypted)
    sha = _pin_real(drops, encrypted=encrypted)
    with pytest.raises(setup_helper.Refused) as e:
        _restore(tok, sha)
    assert e.value.status == 403
    keeps = _real_zip(enterprise_env, monkeypatch, keeps_enterprise=True, encrypted=encrypted)
    sha = _pin_real(keeps, encrypted=encrypted)
    assert _restore(tok, sha) is None
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    sha = _pin_real(drops, encrypted=encrypted)
    assert _restore(boss_tok, sha) is None
    if encrypted:                                                   # the pinned password gone: unreadable, refused
        from spoolwarden import backup
        (backup.backups_dir() / backup.PENDING_PASSWORD).unlink()
        sha = _pin_real(keeps, encrypted=False)
        with pytest.raises(setup_helper.Refused):
            _restore(tok, sha)


# ---------------------------------------------------------------- delegated administration writes: one op each


def _lock_out(uid: str) -> str:
    """Failed tries and a delay marker on the account, as the sign-in engine leaves them; the marker key."""
    from datetime import datetime, timedelta, timezone
    from spoolwarden.enterprise.store.repos import lockout as lockout_repo
    from spoolwarden.enterprise.users import roles_binding as users_roles_binding
    marker = users_roles_binding._delay_marker_prefix(uid) + "probe"
    with get_store("service").write.task("signin") as tx:
        for _ in range(3):
            lockout_repo.attempt_reserve(tx, users.lockout_key_for_account(uid), 600, 100)
        lockout_repo.marker_set(tx, marker, datetime.now(timezone.utc) + timedelta(hours=1))
    return marker


def _locked_state(uid: str, marker: str) -> tuple[int, object]:
    from spoolwarden.enterprise.store.repos import lockout as lockout_repo
    with get_store("service").write.task("signin") as tx:
        return (lockout_repo.attempt_count(tx, users.lockout_key_for_account(uid), 600),
                lockout_repo.marker_live(tx, marker))


def _user_changed_events(username: str) -> list[dict]:
    from spoolwarden import audit_read, events
    evs = events.read(since=0, limit=events.LIMIT_MAX, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [dict(e.get("data") or {}) for e in evs
            if e["kind"] == "enterprise.user_changed" and (e.get("data") or {}).get("target") == username]


def _password_ok(username: str, password: str) -> bool:
    r = _call("enterprise_factor_verify", pending_ref=secrets.token_urlsafe(24), provider="password",
              username=username, proof={"password": password}, client_ip="127.0.0.1")
    return bool(r.get("ok"))


def test_a_delegated_superset_role_resets_a_peers_password_in_one_op(enterprise_env):
    """A custom admin-class role whose role is a superset of the peer's: the password changes, the account is
    unlocked and its sessions revoked, and one enterprise.user_changed event is written, all by the one helper op."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    helpdesk = _role_user("helpdesk", {"enterprise.users": rbac.RW, "system.logs": rbac.RW}, "hd")
    rbac.create_role("logsrw", "Logs", sections={}, functions={"system.logs": rbac.RW})
    peer = users.create_user("peer", "logsrw", password=OPS_PW)
    assert rbac.is_admin_role("logsrw") and rbac.is_admin_role("helpdesk")
    marker = _lock_out(peer["id"])
    peer_tok, _ = enterprise_seal.mint_test_session(peer)
    before = len(_user_changed_events("peer"))
    new_pw = "Peer-new-passw0rd-77"
    r = _call("enterprise_user_op", helpdesk, action="set_password", user_id=peer["id"], password=new_pw)
    assert r.get("ok") is True, r
    assert _password_ok("peer", new_pw) and not _password_ok("peer", OPS_PW)
    assert _locked_state(peer["id"], marker) == (0, None)
    from spoolwarden.enterprise import sessions as ent_sessions
    assert ent_sessions.validate_session(peer_tok, touch=False) is None
    after = _user_changed_events("peer")[before:]
    assert len(after) == 1 and after[0].get("action") == "password_reset", after
    # the MFA reset is the same: one op, unlocked, one event
    marker = _lock_out(peer["id"])
    before = len(_user_changed_events("peer"))
    r = _call("enterprise_mfa_reset", helpdesk, user_id=peer["id"])
    assert r.get("ok") is True, r
    assert _locked_state(peer["id"], marker) == (0, None)
    after = _user_changed_events("peer")[before:]
    assert len(after) == 1 and after[0].get("action") == "mfa_reset", after


def _helper_gate_rows(pg_role_conn, uid: str) -> int:
    with pg_role_conn("postgres") as conn:
        return int(conn.execute("SELECT count(*) FROM identity.helper_attempt WHERE user_id = %s",
                                (uid,)).fetchone()[0])


def test_a_service_side_unlock_never_changes_the_helper_failure_gate(enterprise_env, pg_role_conn):
    """api.account_unlock (users.clear_user_fails in a signed-in administrator's own transaction) is the service-side
    half: it clears the counters and markers it controls, and identity.helper_attempt stays as it was."""
    import hashlib as _hashlib
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    peer = users.create_user("peer3", "operator", password=OPS_PW)
    _multiuser()
    for _ in range(3):
        _auth_crypto._reserve_helper_attempt(peer["id"])
    marker = _lock_out(peer["id"])
    gate = _helper_gate_rows(pg_role_conn, peer["id"])
    assert gate == 3
    tok, _ = enterprise_seal.mint_test_session(users.get_user(boss["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    tok_hash = _hashlib.sha256(tok.encode("utf-8")).digest()
    with get_store("service").read.user(tok_hash) as (rtx, _row):
        target = users.get_user(peer["id"], tx=rtx)
    with get_store("service").write.user(tok_hash) as (tx, _row):
        users.clear_user_fails(peer["id"], tx=tx, account=target)
    assert _locked_state(peer["id"], marker) == (0, None)
    assert _helper_gate_rows(pg_role_conn, peer["id"]) == gate


def test_the_console_unlock_clears_the_helper_gate_and_the_service_counters_in_one_transaction(enterprise_env,
                                                                                                   pg_role_conn,
                                                                                                   monkeypatch):
    """The console's unlock of a local account is the helper op (a password reset): the helper's failure gate and
    the service counters go together, or neither does."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    peer = users.create_user("peer4", "operator", password=OPS_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    for _ in range(3):
        _auth_crypto._reserve_helper_attempt(peer["id"])
    marker = _lock_out(peer["id"])
    # a failure after the unlock, inside the op: nothing of it stays
    real = users.clear_account_lockout

    def unlock_then_fail(uid, *, tx):
        real(uid, tx=tx)
        raise RuntimeError("a later step failed")

    monkeypatch.setattr(users, "clear_account_lockout", unlock_then_fail)
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer4-new-pass-991")
    assert r.get("ok") is False, r
    assert _helper_gate_rows(pg_role_conn, peer["id"]) == 3
    assert _locked_state(peer["id"], marker)[0] == 3
    monkeypatch.setattr(users, "clear_account_lockout", real)
    r = _call("enterprise_user_op", tok, action="set_password", user_id=peer["id"], password="Peer4-new-pass-991")
    assert r.get("ok") is True, r
    assert _helper_gate_rows(pg_role_conn, peer["id"]) == 0
    assert _locked_state(peer["id"], marker) == (0, None)


def test_a_peer_whose_role_is_not_a_subset_is_refused_and_unchanged(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    helpdesk = _role_user("helpdesk", {"enterprise.users": rbac.RW, "system.logs": rbac.RW}, "hd")
    rbac.create_role("spoolsrw", "Spools", sections={}, functions={"spools.inventory": rbac.RW})
    peer = users.create_user("peer2", "spoolsrw", password=OPS_PW)
    marker = _lock_out(peer["id"])
    r = _call("enterprise_user_op", helpdesk, action="set_password", user_id=peer["id"], password="Other-passw0rd-55")
    assert r.get("ok") is False and r["status"] == 403, r
    assert _password_ok("peer2", OPS_PW)
    assert _locked_state(peer["id"], marker)[0] == 3                   # nothing changed, not even the unlock


def test_an_account_holding_the_builtin_administrator_role_is_the_builtin_administrators(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    target = users.create_user("boss2", "administrator", password=ADMIN_PW)
    _multiuser()
    every = {fn: rbac.RW for fns in rbac.SECTIONS.values() for fn in fns}
    custom = _role_user("everything", every, "ev")
    r = _call("enterprise_user_op", custom, action="set_password", user_id=target["id"], password="Boss2-new-pass-123")
    assert r.get("ok") is False and r["status"] == 403, r
    assert _password_ok("boss2", ADMIN_PW)
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_user_op", boss_tok, action="set_password", user_id=target["id"],
              password="Boss2-new-pass-123")
    assert r.get("ok") is True, r
    assert boss["id"] != target["id"]


def test_no_console_or_api_handler_writes_an_account_twice():
    """Static: a Setup Console or Kit API handler that asks the helper to change an account makes no second write for
    it (a session revoke, an unlock, a transaction of its own, an enterprise.user_changed event)."""
    import ast
    pkg = Path(helper_server.__file__).resolve().parents[1]
    account_ops = {"enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_ldap_claim",
                   "session_seals_drop", "enterprise_service_account_op"}
    second_writes = {"revoke_user_sessions", "clear_user_fails", "account_unlock", "attempt_clear",
                     "account_markers_clear", "revoke_session"}
    offenders = []

    def own_nodes(fn):
        """The nodes of `fn` itself, not of the handlers defined inside it (a routes() factory holds many)."""
        out, todo = [], list(ast.iter_child_nodes(fn))
        while todo:
            n = todo.pop()
            out.append(n)
            if not isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)):
                todo.extend(ast.iter_child_nodes(n))
        return out

    for rel in (
        *(str(p.relative_to(pkg).as_posix()) for p in sorted((pkg / "setup_console" / "enterprise").rglob("*.py"))),
        *(f"api/{p.name}" for p in sorted((pkg / "api").glob("*.py"))),
    ):
        tree = ast.parse((pkg / rel).read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            nodes = own_nodes(fn)                   # a lambda in the handler is its own (ast.Lambda is walked)
            consts = {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            asks_helper = bool(consts & account_ops) or (
                any(isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "ask" for n in nodes)
                and bool(consts & {"delete", "patch"}))
            if not asks_helper:
                continue
            for n in nodes:
                if not isinstance(n, ast.Call):
                    continue
                name = n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
                if name in second_writes:
                    offenders.append(f"{rel}:{n.lineno} {fn.name} calls {name}")
                if name == "code_tx" and not any(k.arg == "write" and isinstance(k.value, ast.Constant)
                                                 and k.value.value is False for k in n.keywords):
                    offenders.append(f"{rel}:{n.lineno} {fn.name} opens a write transaction of its own")
                if name == "_emit" and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value in (
                        "enterprise.user_changed", "enterprise.session_revoked", "enterprise.service_account_changed"):
                    offenders.append(f"{rel}:{n.lineno} {fn.name} writes a second {n.args[0].value} event")
    assert offenders == [], "\n".join(offenders)


# ---------------------------------------------------------------- delegated administration refute, rework

CONSOLE_HOST = "workshop-hub"
CONSOLE_BASE = f"https://{CONSOLE_HOST}:8710"
CONSOLE_ORIGIN = {"Origin": CONSOLE_BASE}


def _console(tok: str):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden import setup_page
    from spoolwarden.enterprise import sessions as ent_sessions
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {CONSOLE_HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=CONSOLE_BASE)
    c.cookies.set(ent_sessions.SESSION_COOKIE, tok)
    return c


def _helpdesk_and_peer():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    helpdesk = _role_user("helpdesk", {"enterprise.users": rbac.RW, "system.logs": rbac.RW}, "hd")
    rbac.create_role("logsrw", "Logs", sections={}, functions={"system.logs": rbac.RW})
    peer = users.create_user("peer", "logsrw", password=OPS_PW)
    return helpdesk, peer


def test_the_console_lets_a_superset_role_reset_an_admin_class_peer(enterprise_env):
    """The main delegated case through the Setup Console route (the console follows the helper's may_manage rule):
    password and MFA reset of an admin-class peer whose role is a subset succeed."""
    helpdesk, peer = _helpdesk_and_peer()
    enterprise_seal.root_factor(peer["id"])
    c = _console(helpdesk)
    r = c.post(f"/setup/api/enterprise/users/{peer['id']}/password", headers=CONSOLE_ORIGIN,
               json={"password": "Peer-new-passw0rd-88"})
    assert r.status_code == 200, r.text
    assert _password_ok("peer", "Peer-new-passw0rd-88")
    r = c.post(f"/setup/api/enterprise/users/{peer['id']}/reset-mfa", headers=CONSOLE_ORIGIN, json={})
    assert r.status_code == 200, r.text
    assert not root_mfa.enrolled(peer["id"])


def test_an_ownerless_command_line_key_is_the_builtin_administrators(enterprise_env):
    from spoolwarden.enterprise import service_accounts
    helpdesk, _peer = _helpdesk_and_peer()
    rbac.create_role("logsro", "Logs read", sections={}, functions={"system.logs": rbac.RO})
    _raw, sa = service_accounts.create_service_account("cli-key", "logsro", created_by="cli")   # a subset role
    r = _call("enterprise_service_account_op", helpdesk, action="revoke", sa_id=sa["id"])
    assert r.get("ok") is False and r["status"] == 403, r
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_service_account_op", boss_tok, action="revoke", sa_id=sa["id"])
    assert r.get("ok") is True, r


def test_the_console_session_revoke_is_one_helper_op(enterprise_env):
    """Seal, session and event in the helper's one transaction; the console writes nothing beside it."""
    from spoolwarden.enterprise import sessions as ent_sessions
    helpdesk, peer = _helpdesk_and_peer()
    peer_tok, _ = enterprise_seal.mint_test_session(peer)
    sid = ent_sessions.validate_session(peer_tok, touch=False)["id"]
    from spoolwarden import audit_read, events

    def revoked_events() -> int:
        evs = events.read(since=0, limit=events.LIMIT_MAX, audit=audit_read.decide({"role": "administrator"}))["events"]
        return sum(1 for e in evs if e["kind"] == "enterprise.session_revoked"
                   and (e.get("data") or {}).get("session_id") == sid)

    before = revoked_events()
    r = _console(helpdesk).post(f"/setup/api/enterprise/sessions/{sid}/revoke", headers=CONSOLE_ORIGIN, json={})
    assert r.status_code == 200, r.text
    assert ent_sessions.validate_session(peer_tok, touch=False) is None
    assert revoked_events() == before + 1


def test_the_assurance_floors_hold_on_every_op_on_another_account(enterprise_env, pg_role_conn):
    """admin_min_aal 3, callers at aal 2: dropping an admin-class peer's seals and revoking its factors are refused,
    for a delegated role and for the built-in administrator (one floor check)."""
    from spoolwarden.enterprise import sessions as ent_sessions
    helpdesk, peer = _helpdesk_and_peer()
    enterprise_seal.root_factor(peer["id"])
    peer_tok, _ = enterprise_seal.mint_test_session(peer, mfa_satisfied=True)
    sid = ent_sessions.validate_session(peer_tok, touch=False)["id"]
    with get_store("helper").read.helper() as rtx:
        cids = [m.id for m in cred_repos.list_meta(rtx, peer["id"], state="active") if m.type != "password"]
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    pol = policy.load_policy()
    pol["sessions"]["admin_min_aal"] = 3
    policy.save_policy(pol)
    for tok in (helpdesk, boss_tok):
        r = _call("session_seals_drop", tok, session_ids=[sid])
        assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r.get("error", ""), r
        r = _call("enterprise_factor_revoke", tok, user_id=peer["id"], credential_id=cids[0])
        assert r.get("ok") is False and r["status"] == 403 and "admin_min_aal" in r.get("error", ""), r
    with get_store("helper").read.helper() as rtx:
        assert len([m for m in cred_repos.list_meta(rtx, peer["id"], state="active") if m.type != "password"]) \
            == len(cids)
    assert ent_sessions.validate_session(peer_tok, touch=False) is not None


def test_two_builtin_administrators_disabling_each_other_at_once_leave_one(enterprise_env, pg_role_conn):
    """The race, on two real helper connections (production serves each request in its own helper process): A locks
    the built-in administrators and disables boss2 without committing; B's count under the same lock waits for A,
    then sees one left, so B's disable of boss is refused."""
    import threading
    from types import SimpleNamespace
    from spoolwarden.enterprise.store.repos import users as users_repo
    a = users.create_user("boss", "administrator", password=ADMIN_PW)
    b = users.create_user("boss2", "administrator", password=ADMIN_PW)
    conn_a = pg_role_conn("helper_w")
    conn_b = pg_role_conn("helper_w")
    tx_a = SimpleNamespace(cur=conn_a.cursor())
    assert users_repo.lock_active_builtin_admins(tx_a) == 2
    tx_a.cur.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (b["id"],))
    seen: dict[str, int] = {}

    def b_counts():
        seen["b"] = users_repo.lock_active_builtin_admins(SimpleNamespace(cur=conn_b.cursor()))
        conn_b.rollback()

    t = threading.Thread(target=b_counts)
    t.start()
    t.join(2)
    assert t.is_alive(), "B did not wait for A's lock"
    conn_a.commit()
    t.join(30)
    assert seen.get("b") == 1                          # B refuses: the last active built-in administrator stays
    assert users.get_user(a["id"])["active"] is True


def test_the_helper_counts_and_writes_under_one_lock(enterprise_env, monkeypatch):
    """The helper's disable counts the built-in administrators under that lock in the transaction that writes."""
    from spoolwarden.enterprise.store.repos import users as users_repo
    users.create_user("boss", "administrator", password=ADMIN_PW)
    b = users.create_user("boss2", "administrator", password=ADMIN_PW)
    seen: list[tuple[str, int]] = []
    real_lock, real_update = users_repo.lock_active_builtin_admins, users_repo.update_user

    def lock(tx, **kw):
        seen.append(("lock", id(tx)))
        return real_lock(tx, **kw)

    def update(tx, *args, **kw):
        seen.append(("update", id(tx)))
        return real_update(tx, *args, **kw)

    monkeypatch.setattr(users_repo, "lock_active_builtin_admins", lock)
    monkeypatch.setattr(users_repo, "update_user", update)
    r = _call("enterprise_user_op", action="update", user_id=b["id"], active=False, code=CODE)
    assert r.get("ok") is True, r
    assert [k for k, _ in seen] == ["lock", "update"] and seen[0][1] == seen[1][1], seen


def _set_role_on_second_connection(pg_role_conn, user_id: str, role_id: str) -> None:
    """A role change that commits on another connection (another helper request, the command line)."""
    with pg_role_conn("postgres") as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE identity.app_user SET role_id = %s WHERE id = %s", (role_id, user_id))
        conn.commit()


def test_a_caller_demoted_between_the_check_and_the_write_is_refused(enterprise_env, pg_role_conn, monkeypatch):
    """The race: `_access` allows helpdesk's password reset of a peer; before the op's write, helpdesk is demoted on
    a second connection. The op authorizes again in its own write transaction (the caller's row FOR SHARE) and
    refuses: the password is unchanged."""
    helpdesk, peer = _helpdesk_and_peer()
    hd = users.get_by_username("hd")
    real = _auth_crypto._validate_new_password      # runs after _access, before the op's write transaction

    def demote_then_validate(*a, **k):
        _set_role_on_second_connection(pg_role_conn, hd["id"], "viewer")
        return real(*a, **k)

    monkeypatch.setattr(_auth_crypto, "_validate_new_password", demote_then_validate)
    r = _call("enterprise_user_op", helpdesk, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-99")
    assert r.get("ok") is False and r["status"] == 403, r
    assert _password_ok("peer", OPS_PW)


def test_a_target_promoted_between_the_check_and_the_write_is_refused(enterprise_env, pg_role_conn, monkeypatch):
    helpdesk, peer = _helpdesk_and_peer()
    real = _auth_crypto._validate_new_password

    def promote_then_validate(*a, **k):
        _set_role_on_second_connection(pg_role_conn, peer["id"], "administrator")
        return real(*a, **k)

    monkeypatch.setattr(_auth_crypto, "_validate_new_password", promote_then_validate)
    r = _call("enterprise_user_op", helpdesk, action="set_password", user_id=peer["id"], password="Peer-new-passw0rd-99")
    assert r.get("ok") is False and r["status"] == 403, r
    assert _password_ok("peer", OPS_PW)


def test_the_recheck_holds_the_rows_until_the_write_commits(enterprise_env, pg_role_conn):
    """A role change on a second connection waits while the op's transaction holds the caller's and the target's
    rows FOR SHARE."""
    import threading
    from types import SimpleNamespace
    from spoolwarden.enterprise.store.repos import users as users_repo
    _helpdesk, peer = _helpdesk_and_peer()
    hd = users.get_by_username("hd")
    conn_a = pg_role_conn("helper_w")
    held = users_repo.lock_for_share(SimpleNamespace(cur=conn_a.cursor()), [hd["id"], peer["id"]])
    assert held[hd["id"]][0] == "helpdesk" and held[peer["id"]][0] == "logsrw"
    done: dict[str, bool] = {}

    def demote():
        with pg_role_conn("postgres") as conn:
            conn.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (hd["id"],))
            conn.commit()
        done["x"] = True

    t = threading.Thread(target=demote)
    t.start()
    t.join(2)
    assert t.is_alive() and not done, "the change did not wait for the held rows"
    conn_a.rollback()
    t.join(30)
    assert done.get("x") is True


# ---------------------------------------------------------------- nobody manages their own account


@pytest.mark.parametrize("who", ["administrator", "helpdesk"])
def test_nobody_manages_their_own_account_through_user_management(enterprise_env, who):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    if who == "administrator":
        users.create_user("boss2", "administrator", password=ADMIN_PW)    # not the last one
        tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
        me = users.get_by_username("boss")
    else:
        tok = _role_user("helpdesk", {"enterprise.users": rbac.RW, "system.logs": rbac.RW}, "hd")
        me = users.get_by_username("hd")
    own = [
        ("enterprise_user_op", {"action": "set_password", "user_id": me["id"], "password": "Own-new-passw0rd-11"}),
        ("enterprise_user_op", {"action": "update", "user_id": me["id"], "role": "viewer"}),
        ("enterprise_user_op", {"action": "update", "user_id": me["id"], "active": False}),
        ("enterprise_user_op", {"action": "delete", "user_id": me["id"]}),
        ("enterprise_mfa_reset", {"user_id": me["id"]}),
        ("enterprise_enrol_code_issue", {"user_id": me["id"]}),
    ]
    for op, req in own:
        r = _call(op, tok, **req)
        assert r.get("ok") is False and r["status"] == 403 and r.get("code") == "own_account_self_service", (op, r)
    assert users.get_by_username(me["username"])["role"] == me["role"]
    # one's own display name is no security attribute; revoking one's own sessions stays allowed
    assert _call("enterprise_user_op", tok, action="update", user_id=me["id"], display_name="Me").get("ok") is True
    # the Setup Console route answers the same, with the catalogue code the page shows as text
    r = _console(tok).post(f"/setup/api/enterprise/users/{me['id']}/password", headers=CONSOLE_ORIGIN,
                           json={"password": "Own-new-passw0rd-11"})
    assert r.status_code == 403 and r.json().get("code") == "own_account_self_service", r.text


def test_own_sessions_may_still_be_revoked_and_root_still_recovers(enterprise_env, monkeypatch, capsys):
    from spoolwarden.enterprise import sessions as ent_sessions
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    other, _ = enterprise_seal.mint_test_session(users.get_by_username("boss"), mfa_satisfied=True)
    sid = ent_sessions.validate_session(other, touch=False)["id"]
    assert _call("session_seals_drop", tok, session_ids=[sid]).get("ok") is True
    assert ent_sessions.validate_session(other, touch=False) is None
    monkeypatch.setattr(enterprise_ops, "_ask_new_password", lambda *a, **k: "Rootset-long-pass-2026")
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "reset-password", "boss"])
    assert rc == 0, err
    assert _password_ok("boss", "Rootset-long-pass-2026")


def test_the_own_account_text_is_in_every_catalogue():
    import json as _json
    root = Path(helper_server.__file__).resolve().parents[3] / "strings"
    for lang in ("en", "de", "ru"):
        cat = _json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))
        assert cat.get("ent_own_account_self_service"), lang
    assert _access_floors.OWN_ACCOUNT_CODE == "own_account_self_service"


# ---------------------------------------------------------------- the setup-code grant


def test_a_setup_code_grant_does_not_travel_to_another_client(enterprise_env):
    r = setup_helper.handle({"op": "check", "code": CODE, "client": "10.0.0.5"})
    assert r.get("ok") is True and r.get("grant_ref") and r.get("admin_level") is True, r
    other = setup_helper.handle({"op": "enterprise_ldap_sync_op", "action": "accounts", "grant_ref": r["grant_ref"],
                                 "client": "10.0.0.6"})
    assert other.get("ok") is False and other["status"] == 401 and other.get("field") == "grant_ref", other
    same = setup_helper.handle({"op": "enterprise_ldap_sync_op", "action": "accounts", "grant_ref": r["grant_ref"],
                                "client": "10.0.0.5"})
    assert same["status"] == 403 and "LDAP sign-in is off" in same.get("error", ""), same    # past the access check


def test_the_grant_level_follows_the_builtin_administrator(enterprise_env, monkeypatch):
    rbac.create_role("itops", "IT operations", sections={}, functions={"system.features": rbac.RW})
    toggles = {"multiuser_login": True, "setup_code_fallback": False}
    monkeypatch.setattr(helper_tx, "_CALLER", {"sealed": True, "role": "itops"})
    assert helper_access._code_grant_admin_level(toggles) is False
    monkeypatch.setattr(helper_tx, "_CALLER", {"sealed": True, "role": "administrator"})
    assert helper_access._code_grant_admin_level(toggles) is True
    monkeypatch.setattr(helper_tx, "_CALLER", {})
    assert helper_access._code_grant_admin_level({"multiuser_login": False}) is True


# ---------------------------------------------------------------- service accounts, phishing-resistant toggles


def test_the_helper_caps_a_service_accounts_lifetime(enterprise_env):
    from spoolwarden.enterprise import service_accounts
    too_long = _call("enterprise_service_account_op", action="create", name="sa-long", role="viewer",
                     expires_in_days=service_accounts.MAX_LIFETIME_DAYS + 1, code=CODE)
    assert too_long.get("ok") is False and too_long["status"] == 400 and too_long.get("field") == "expires_in_days"
    ok = _call("enterprise_service_account_op", action="create", name="sa-max", role="viewer",
               expires_in_days=service_accounts.MAX_LIFETIME_DAYS, code=CODE)
    assert ok.get("ok") is True, ok


def test_the_phishing_resistant_toggles_are_security_critical(enterprise_env):
    assert set(policy.PHISHING_RESISTANT_TOGGLES) <= helper_access._SECURITY_CRITICAL_TOGGLES
    for key in policy.PHISHING_RESISTANT_TOGGLES:
        assert helper_access._enterprise_requires_admin("enterprise_policy_set", {"toggles": {key: True}}) is True


# ---------------------------------------------------------------- seals and seeds


def test_session_unseal_needs_a_live_session_token(enterprise_env):
    fake = "fks_" + "x" * 43
    r = _call("session_unseal", fake)
    assert r.get("ok") is False and r["status"] == 403, r


def test_a_totp_seed_opens_only_as_the_credential_it_was_sealed_to(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    cred_id, secret, _plain, _hashes, _exp = root_mfa.begin_credential(boss["id"])
    with get_store("helper").write.helper() as tx:
        row = cred_repos.get_pending_totp(tx, boss["id"], credential_id=cred_id)
    assert row is not None
    seed_enc = row[1]
    assert root_mfa.decrypt_seed(boss["id"], seed_enc, credential_id=cred_id) == secret
    with pytest.raises(root_mfa.RootMfaError):
        root_mfa.decrypt_seed(boss["id"], seed_enc, credential_id="another-credential")
    unbound = root_mfa.encrypt_seed(boss["id"], secret)          # sealed to the account alone
    with pytest.raises(root_mfa.RootMfaError):
        root_mfa.decrypt_seed(boss["id"], unbound, credential_id=cred_id)


# ---------------------------------------------------------------- break-glass is an overlay; Enterprise off refuses


def _run_cli(monkeypatch, capsys, argv: list[str]):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    rc = cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


@pytest.mark.parametrize("sub", ["emergency-unlock", "disable-login"])
def test_break_glass_clear_keeps_login_on_with_the_database_up(enterprise_env, monkeypatch, capsys, sub):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", sub, "--yes"])
    assert rc == (1 if sub == "disable-login" else 0), err
    assert policy.get_toggles()["multiuser_login"] is True  # no HTTP overlay.
    assert policy.get_toggles(apply_break_glass=False)["multiuser_login"] is True
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "break-glass", "clear", "--yes"])
    assert rc == 0, err
    assert policy.get_toggles()["multiuser_login"] is True


@pytest.mark.parametrize("sub", ["emergency-unlock", "disable-login"])
def test_break_glass_commands_refuse_on_a_base_install(tmp_path, monkeypatch, capsys, sub):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    config.save({"modules": {"server": True}})
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", sub, "--yes"])
    assert rc == 1 and "Enterprise is off" in err, err
    assert not (tmp_path / "etc" / "enterprise").exists()
    assert not list((tmp_path / "state").rglob("*spool*"))
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "status"])
    assert rc == 0 and "Enterprise: off" in out


# ---------------------------------------------------------------- master key rotation


def _key_text() -> str:
    return secrets_store._master_key_path().read_text(encoding="utf-8")


def test_a_rotation_rolled_back_after_the_rows_were_reencrypted_keeps_the_secrets_readable(enterprise_env):
    users.set_secret("ldap_bind_pw", "bind-pw-1")
    before = _key_text()
    with pytest.raises(RuntimeError):
        with get_store("helper").write.helper() as tx:
            assert users.rotate_secrets_master_key(tx=tx) >= 1
            raise RuntimeError("the event append failed")
    assert _key_text() == before                                         # not replaced before a commit
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-1"
    assert secrets_store.finish_key_rotation(committed=False) is False
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-1"


def test_the_rotate_command_replaces_the_key_only_after_its_transaction_commits(enterprise_env, monkeypatch, capsys):
    users.set_secret("siem_webhook_secret", "whsec-2")
    before = _key_text()
    real_queue = cmd_enterprise._queue_enterprise_event

    def boom(*_a, **_k):
        raise RuntimeError("the event append failed")

    monkeypatch.setattr(cmd_enterprise, "_queue_enterprise_event", boom)
    with pytest.raises(RuntimeError):
        _run_cli(monkeypatch, capsys, ["enterprise", "rotate-master-key", "--yes"])
    assert _key_text() == before and not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("siem_webhook_secret") == "whsec-2"
    monkeypatch.setattr(cmd_enterprise, "_queue_enterprise_event", real_queue)
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "rotate-master-key", "--yes"])
    assert rc == 0, err
    assert _key_text() != before and not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("siem_webhook_secret") == "whsec-2"


def test_a_rotation_that_died_between_commit_and_key_replace_is_finished_next_time(enterprise_env):
    users.set_secret("oidc_client_secret", "oidc-3")
    before = _key_text()
    with get_store("helper").write.helper() as tx:
        users.rotate_secrets_master_key(tx=tx)
    # the process dies here: rows under the new key, the new key still in master.key.new
    assert _key_text() == before and secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("oidc_client_secret") == "oidc-3"
    users.rotate_secrets_master_key()
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("oidc_client_secret") == "oidc-3"


def _crash_after_commit() -> None:
    """A rotation whose transaction committed, then the process died before the key file was replaced."""
    with get_store("helper").write.helper() as tx:
        users.rotate_secrets_master_key(tx=tx)
    assert secrets_store._new_master_key_path().exists()


@pytest.fixture
def fake_creds(enterprise_env, monkeypatch):
    def fake(args, data=None):
        if args[0] == "encrypt":
            return b"FAKECRED:" + data
        return Path(args[2]).read_bytes()[len(b"FAKECRED:"):]
    monkeypatch.setenv("FK_CREDSTORE", str(enterprise_env / "credstore"))
    monkeypatch.setattr(secrets_store, "_systemd_creds", fake, raising=False)
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True, raising=False)
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: True, raising=False)


def test_a_key_mode_switch_after_a_crashed_rotation_keeps_every_secret(enterprise_env, fake_creds):
    """The refuter's first sequence: commit, crash, then key-mode auto (use_credential). It used to delete both key
    files while the rows were under master.key.new; now it finishes the rotation first."""
    users.set_secret("ldap_bind_pw", "bind-pw-9")
    _crash_after_commit()
    assert secrets_store.use_credential() is True
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-9"


def test_a_key_import_after_a_crashed_rotation_finishes_it_first(enterprise_env):
    users.set_secret("ldap_bind_pw", "bind-pw-8")
    _crash_after_commit()
    pending = base64.b64decode(secrets_store._new_master_key_path().read_bytes().strip())
    secrets_store.install_kek(pending)                  # the operator puts the same (new) key in place
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-8"


def test_a_secret_saved_after_a_crashed_rotation_does_not_block_the_next_rotation(enterprise_env):
    """The refuter's second sequence: commit, crash, then a secret save, then rotate. The save goes under the new
    key; a value written under the old key meanwhile is moved to it when the rotation is finished."""
    from spoolwarden.enterprise.store.repos import secrets as secret_repos
    users.set_secret("ldap_bind_pw", "bind-pw-7")
    old_kek = base64.b64decode(secrets_store._master_key_path().read_bytes().strip())
    _crash_after_commit()
    users.set_secret("siem_webhook_secret", "whsec-7")
    with get_store("helper").write.helper() as tx:          # written under the old key (an older process)
        secret_repos.set_config_secret(tx, "oidc_client_secret",
                                       secrets_store._encrypt_with_kek(old_kek, "oidc_client_secret", "oidc-7"),
                                       "test")
    assert users.rotate_secrets_master_key() >= 3
    assert not secrets_store._new_master_key_path().exists()
    for name, val in (("ldap_bind_pw", "bind-pw-7"), ("siem_webhook_secret", "whsec-7"),
                      ("oidc_client_secret", "oidc-7")):
        assert secrets_store.get_config_secret(name) == val


def test_with_the_database_down_a_key_switch_refuses_and_keeps_the_unfinished_rotation(enterprise_env,
                                                                                       fake_creds, monkeypatch):
    from spoolwarden.enterprise import store as store_mod
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    users.set_secret("ldap_bind_pw", "bind-pw-6")
    _crash_after_commit()
    real_get = store_mod.get

    def down(*_a, **_k):
        raise StoreUnavailable("pg down")

    monkeypatch.setattr(store_mod, "get", down)
    with pytest.raises(StoreUnavailable):
        secrets_store.use_credential()
    monkeypatch.setattr(store_mod, "get", real_get)
    assert secrets_store._new_master_key_path().exists() and secrets_store._master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-6"


# ---------------------------------------------------------------- root in the PostgreSQL config folder


def _conf_dir(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "root"
    conf = cluster.cluster_etc_dir(16, root=root)
    conf.mkdir(parents=True)
    return root, conf


def _victim(tmp_path: Path) -> Path:
    v = tmp_path / "master.key"
    v.write_bytes(b"root-only secret\n")
    os.chmod(v, 0o600)
    return v


@POSIX
def test_managed_pg_file_write_follows_no_swapped_link(tmp_path, monkeypatch):
    """The reviewer's proof: the temporary file swapped for a link to a 0600 file just before root sets its mode."""
    _root, conf = _conf_dir(tmp_path)
    victim = _victim(tmp_path)
    swapped: list[str] = []

    def swap_tmp() -> None:
        if swapped:
            return
        for name in os.listdir(conf):
            if name.startswith(".pg_hba.conf.") and name.endswith(".tmp"):
                os.unlink(conf / name)
                os.symlink(victim, conf / name)
                swapped.append(name)

    real_chmod, real_fchmod = os.chmod, os.fchmod

    def chmod(path, mode, *a, **k):
        swap_tmp()
        return real_chmod(path, mode, *a, **k)

    def fchmod(fd, mode):
        swap_tmp()
        return real_fchmod(fd, mode)

    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "fchmod", fchmod)
    cluster._write_managed_pg_file(conf / "pg_hba.conf", b"local all all reject\n")
    monkeypatch.undo()
    assert swapped
    assert stat.S_IMODE(os.stat(victim).st_mode) == 0o600
    assert victim.read_bytes() == b"root-only secret\n"


@POSIX
def test_managed_pg_file_replaces_a_link_at_its_name_and_never_writes_through_it(tmp_path):
    root, conf = _conf_dir(tmp_path)
    victim = _victim(tmp_path)
    os.symlink(victim, conf / "pg_hba.conf")
    cluster._apply_managed_config(16, root=root, initial=False, emit_drift=False)
    hba = conf / "pg_hba.conf"
    assert not hba.is_symlink() and hba.read_text(encoding="utf-8") == cluster.render_pg_hba()
    assert victim.read_bytes() == b"root-only secret\n" and stat.S_IMODE(os.stat(victim).st_mode) == 0o600


@POSIX
def test_a_cluster_folder_swapped_for_a_link_is_refused(tmp_path):
    root, conf = _conf_dir(tmp_path)
    elsewhere = tmp_path / "root-only"
    elsewhere.mkdir(mode=0o700)
    os.rmdir(conf)
    os.symlink(elsewhere, conf)
    with pytest.raises(safe_fs.Refused):
        cluster._write_managed_pg_file(conf / "pg_hba.conf", b"local all all reject\n")
    with pytest.raises(safe_fs.Refused):
        cluster.write_marker(16, root=root)
    assert os.listdir(elsewhere) == []


@POSIX
def test_the_marker_never_writes_through_a_planted_temporary_link(tmp_path):
    root, conf = _conf_dir(tmp_path)
    victim = _victim(tmp_path)
    os.symlink(victim, conf / (cluster.MARKER_NAME + ".tmp"))
    cluster.write_marker(16, installed_packages=["postgresql-16"], root=root)
    assert victim.read_bytes() == b"root-only secret\n"
    assert (cluster.read_marker(16, root=root) or {}).get("installed_packages") == "postgresql-16"


@POSIX
def test_a_link_raced_in_at_the_temporary_name_or_the_target_gets_nothing(tmp_path, monkeypatch):
    _root, conf = _conf_dir(tmp_path)
    victim = _victim(tmp_path)

    def plant_at_tmp(step: str, where: str) -> None:
        if step == "open_file" and where.endswith(".tmp"):
            os.symlink(victim, where)

    monkeypatch.setattr(safe_fs, "race_hook", plant_at_tmp)
    with pytest.raises(FileExistsError):
        cluster._write_managed_pg_file(conf / "pg_hba.conf", b"local all all reject\n")
    assert victim.read_bytes() == b"root-only secret\n" and stat.S_IMODE(os.stat(victim).st_mode) == 0o600

    def plant_at_target(step: str, where: str) -> None:
        if step == "replace" and where.endswith("pg_ident.conf"):
            os.symlink(victim, where)

    monkeypatch.setattr(safe_fs, "race_hook", plant_at_target)
    cluster._write_managed_pg_file(conf / "pg_ident.conf", b"# ident\n")
    assert not (conf / "pg_ident.conf").is_symlink()
    assert victim.read_bytes() == b"root-only secret\n" and stat.S_IMODE(os.stat(victim).st_mode) == 0o600


@POSIX
def test_as_root_owner_and_mode_are_set_on_the_new_files_descriptor_only(tmp_path, monkeypatch):
    _root, conf = _conf_dir(tmp_path)
    by_fd: list[int] = []
    by_path: list[str] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(cluster, "_postgres_gid", lambda: os.getgid())
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: by_fd.append(os.fstat(fd).st_ino))
    monkeypatch.setattr(os, "chown", lambda p, *a, **k: by_path.append(str(p)))
    monkeypatch.setattr(os, "lchown", lambda p, *a, **k: by_path.append(str(p)))
    cluster._write_managed_pg_file(conf / "pg_hba.conf", b"local all all reject\n")
    monkeypatch.undo()
    assert by_path == []
    assert by_fd == [os.lstat(conf / "pg_hba.conf").st_ino]
    assert stat.S_IMODE(os.lstat(conf / "pg_hba.conf").st_mode) == 0o640


@pytest.mark.parametrize("point", ["between two rows", "after the commit"])
def test_a_broken_off_rotation_leaves_every_secret_readable(enterprise_env, monkeypatch, point):
    """One transaction holds every row; whatever breaks it off, each secret opens with one of the two keys."""
    from spoolwarden.enterprise.store.repos import forms
    users.set_secret("ldap_bind_pw", "bind-pw-8")
    sealed = forms.Sealed("O17")
    with get_store("helper").write.helper() as tx:
        sealed.put(tx, "private", "kept", actor="test")
    before = _key_text()

    def boom(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as broken:
        if point == "after the commit":
            broken.setattr(secrets_store, "commit_new_kek", boom)
        else:
            real, done = secrets_store._encrypt_with_kek, []

            def one_then_boom(*args):
                if done:
                    boom()
                done.append(1)
                return real(*args)

            broken.setattr(secrets_store, "_encrypt_with_kek", one_then_boom)
        with pytest.raises(KeyboardInterrupt):
            secrets_store.rotate_all_secrets()
    if point == "between two rows":
        assert _key_text() == before and not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-8"
    with get_store("helper").write.helper() as tx:
        assert sealed.get(tx, "private") == "kept"


# ---------------------------------------------------------------- the web unit's key (D456.2)


def _as_web_unit(monkeypatch, tmp_path: Path, name: str) -> Path:
    """A credentials folder holding what the web unit's drop-in hands it from `web.key`, and nothing else."""
    cred = tmp_path / name
    cred.mkdir()
    (cred / secrets_store.WEB_CREDENTIAL_NAME).write_bytes(secrets_store.web_key_path().read_bytes())
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred))
    monkeypatch.setattr(secrets_store, "_master_key_path", lambda: tmp_path / "not-given" / "master.key")
    return cred


def test_the_web_unit_opens_its_sealed_secrets_with_its_own_key_only(enterprise_env, monkeypatch, tmp_path):
    from spoolwarden.enterprise.store.repos import forms
    web_store, other = forms.Sealed("O17"), forms.Sealed("O20")
    with get_store("helper").write.helper() as tx:
        web_store.put(tx, "private", "web-value", actor="test")
        other.put(tx, "private", "server-value", actor="test")
        sealed_for_server = other.records.get(tx, "private")["value_enc"]
    users.set_secret("ldap_bind_pw", "bind-pw-9")
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    assert secrets_store.refresh_web_key() is True and secrets_store.refresh_web_key() is False
    master = secrets_store._load_or_create_kek(create=False)
    assert base64.b64decode(secrets_store.web_key_path().read_bytes().strip()) != master
    monkeypatch.setattr(secrets_store, "_is_root", lambda: False)
    _as_web_unit(monkeypatch, tmp_path, "cred")
    with get_store("web").read.plain() as tx:
        assert web_store.get(tx, "private") == "web-value"
    with pytest.raises(secrets_store.SecretsError):
        secrets_store.decrypt_secret("sealed:O20:private", sealed_for_server)
    assert not (tmp_path / "not-given").exists()


def test_a_master_key_change_renews_the_web_key_too(enterprise_env, monkeypatch, tmp_path):
    from spoolwarden.enterprise.store.repos import forms
    web_store = forms.Sealed("O17")
    with get_store("helper").write.helper() as tx:
        web_store.put(tx, "private", "web-value", actor="test")
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    secrets_store.refresh_web_key()
    old = secrets_store.web_key_path().read_bytes()
    secrets_store.rotate_all_secrets()
    assert secrets_store.web_key_path().read_bytes() != old
    monkeypatch.setattr(secrets_store, "_is_root", lambda: False)
    _as_web_unit(monkeypatch, tmp_path, "cred")
    with get_store("web").read.plain() as tx:
        assert web_store.get(tx, "private") == "web-value"


def test_the_web_unit_gets_its_key_and_never_the_master_keys(enterprise_env, monkeypatch):
    from spoolwarden.apply import systemd_units
    assert systemd_units.web_key_dropin_text() is None
    secrets_store._write_root_file(secrets_store.web_key_path(), base64.b64encode(b"w" * 32), 0o600)
    text = systemd_units.web_key_dropin_text()
    assert f"LoadCredential={secrets_store.WEB_CREDENTIAL_NAME}:{secrets_store.web_key_path()}" in text
    assert secrets_store.CREDENTIAL_NAME not in text and "master.key" not in text
    assert systemd_units.WEB_UNIT not in systemd_units.ENTERPRISE_KEY_UNITS


def test_an_unreadable_new_key_is_an_error_that_names_the_fix(enterprise_env, monkeypatch):
    """A rotation killed after its commit leaves `master.key.new`, which only root can read."""
    users.set_secret("ldap_bind_pw", "bind-pw-10")
    stored = secrets_store._encrypt_with_kek(b"n" * 32, "ldap_bind_pw", "new")
    secrets_store._write_root_file(secrets_store._new_master_key_path(), base64.b64encode(b"n" * 32), 0o600)
    real = secrets_store._read_root_file

    def hub_user(path, *args, **kwargs):
        if path == secrets_store._new_master_key_path():
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(secrets_store, "_read_root_file", hub_user)
    for call in (lambda: secrets_store.encrypt_secret("ldap_bind_pw", "x"),
                 lambda: secrets_store.decrypt_secret("ldap_bind_pw", stored)):
        with pytest.raises(secrets_store.SecretsError, match="rotate-master-key"):
            call()


def test_the_first_apply_without_a_master_key_makes_one_and_the_web_key(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    assert not secrets_store._master_key_path().exists()
    assert secrets_store.ensure_key_file() is True and secrets_store.ensure_key_file() is False
    assert secrets_store.refresh_web_key() is True
    master = secrets_store._load_or_create_kek(create=False)
    assert base64.b64decode(secrets_store.web_key_path().read_bytes().strip()) == secrets_store.derive_web_key(master)


def test_in_credential_mode_the_web_key_is_a_credential_of_its_own(enterprise_env, fake_creds, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    users.set_secret("ldap_bind_pw", "bind-pw-11")
    secrets_store.use_credential()
    secrets_store.refresh_web_key()
    assert secrets_store.web_credential_path().is_file() and not secrets_store.web_key_path().exists()
    assert secrets_store.refresh_web_key() is False
    secrets_store._write_root_file(secrets_store.web_key_path(), b"left by a crash", 0o600)
    assert secrets_store.refresh_web_key() is True and not secrets_store.web_key_path().exists()
    fake = secrets_store._systemd_creds

    def checking(args, data=None):
        if args[0] == "decrypt" and not Path(args[2]).read_bytes().startswith(b"FAKECRED:"):
            raise secrets_store.SecretsError("systemd-creds decrypt failed")
        return fake(args, data)

    monkeypatch.setattr(secrets_store, "_systemd_creds", checking)
    secrets_store._write_root_file(secrets_store.web_credential_path(), b"does not decrypt", 0o600)
    assert secrets_store.refresh_web_key() is True and secrets_store.refresh_web_key() is False


def test_a_web_key_that_cannot_be_written_does_not_fail_a_finished_rotation(enterprise_env, monkeypatch):
    users.set_secret("ldap_bind_pw", "bind-pw-12")
    before = _key_text()

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(secrets_store, "refresh_web_key", lambda: False)
    real = secrets_store.commit_new_kek

    def commit(new_path):
        monkeypatch.setattr(secrets_store, "refresh_web_key", boom)
        real(new_path)

    monkeypatch.setattr(secrets_store, "commit_new_kek", commit)
    assert secrets_store.rotate_all_secrets() >= 1
    assert _key_text() != before and secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-12"
