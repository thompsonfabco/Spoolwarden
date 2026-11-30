"""The root helper's recent-proof window and its one meaning of "administrator", the setup-code grant, seal and seed
bindings, service-account lifetimes on the helper path, break-glass as an overlay (and refused with Enterprise off),
master key rotation that commits before it replaces the key file, and root's writes in the PostgreSQL config folder
that postgres owns (descriptors only: no link followed, no mode or owner set by path)."""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import enterprise_seal
import pytest

from filament_kit import cli, config, pairing, safe_fs, setup_code, setup_helper
from filament_kit.enterprise import mfa, policy, rbac, root_mfa, secrets_store, users
from filament_kit.enterprise.auth import helper_client
from filament_kit.enterprise.store import cluster
from filament_kit.enterprise.store import get as get_store
from filament_kit.enterprise.store.repos import credentials as cred_repos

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
    with pg_role_conn("postgres") as conn:
        conn.execute("SET session_replication_role = replica")     # past the assurance guard trigger
        conn.execute(
            "UPDATE auth.session SET auth_time = auth_time - make_interval(secs => %s) WHERE token_hash = %s",
            (seconds, hashlib.sha256(tok.encode("utf-8")).digest()),
        )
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
    _set_window(10 ** 9)
    assert policy.load_policy()["sessions"]["root_op_max_age_s"] == policy.ROOT_OP_MAX_AGE_LIMIT_S
    _set_window(0)
    _age(pg_role_conn, tok, 10 ** 6)
    r = _call("enterprise_role_op", tok, action="create", id="r2", name="R2", sections={"spools": 1})
    assert r.get("ok") is True, r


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


def _itops() -> str:
    """A custom role with system.features RW and nothing else: admin-class by rbac's rule, not an administrator."""
    rbac.create_role("itops", "IT operations", sections={}, functions={"system.features": rbac.RW})
    assert rbac.is_admin_role("itops")
    users.create_user("ops", "itops", password=OPS_PW)
    tok, _ = enterprise_seal.seal_local_browser_session("ops", OPS_PW)
    return tok


def test_a_custom_system_role_cannot_switch_enterprise_off(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _itops()
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("ok") is False and r["status"] == 403, r
    assert config.load()["modules"]["enterprise"] is True
    assert setup_helper._drops_enterprise("module", {"name": "enterprise", "on": False}) is True
    assert setup_helper._drops_enterprise("module", {"name": "enterprise", "on": True}) is False
    assert setup_helper._enterprise_requires_admin("module", {"name": "enterprise", "on": False}) is True


def test_an_administrator_switching_enterprise_off_needs_a_fresh_proof(enterprise_env, pg_role_conn):
    tok, _boss = _sealed_admin()
    _age(pg_role_conn, tok, 1000)
    r = _call("module", tok, name="enterprise", on=False)
    assert r.get("code") == "step_up_required", r
    assert config.load()["modules"]["enterprise"] is True


def test_an_admin_class_custom_role_is_no_administrator_at_the_break_glass_ops(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(setup_code_fallback=False)
    tok = _itops()
    r = _call("trust_list", tok, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r
    boss_tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    assert _call("trust_list", boss_tok, code=CODE).get("ok") is True
    assert setup_helper._is_administrator("administrator") and not setup_helper._is_administrator("itops")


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


def test_the_grant_level_follows_the_one_administrator_predicate(monkeypatch):
    toggles = {"multiuser_login": True, "setup_code_fallback": False}
    monkeypatch.setattr(setup_helper, "_CALLER", {"sealed": True, "role": "itops"})
    assert setup_helper._code_grant_admin_level(toggles) is False
    monkeypatch.setattr(setup_helper, "_CALLER", {"sealed": True, "role": "administrator"})
    assert setup_helper._code_grant_admin_level(toggles) is True
    monkeypatch.setattr(setup_helper, "_CALLER", {})
    assert setup_helper._code_grant_admin_level({"multiuser_login": False}) is True


# ---------------------------------------------------------------- service accounts, phishing-resistant toggles


def test_the_helper_caps_a_service_accounts_lifetime(enterprise_env):
    from filament_kit.enterprise import service_accounts
    too_long = _call("enterprise_service_account_op", action="create", name="sa-long", role="viewer",
                     expires_in_days=service_accounts.MAX_LIFETIME_DAYS + 1, code=CODE)
    assert too_long.get("ok") is False and too_long["status"] == 400 and too_long.get("field") == "expires_in_days"
    ok = _call("enterprise_service_account_op", action="create", name="sa-max", role="viewer",
               expires_in_days=service_accounts.MAX_LIFETIME_DAYS, code=CODE)
    assert ok.get("ok") is True, ok


def test_the_phishing_resistant_toggles_are_security_critical(enterprise_env):
    assert set(policy.PHISHING_RESISTANT_TOGGLES) <= setup_helper._SECURITY_CRITICAL_TOGGLES
    for key in policy.PHISHING_RESISTANT_TOGGLES:
        assert setup_helper._enterprise_requires_admin("enterprise_policy_set", {"toggles": {key: True}}) is True


# ---------------------------------------------------------------- seals and seeds


def test_session_unseal_needs_a_live_session_token(enterprise_env):
    fake = "fks_" + "x" * 43
    r = _call("session_unseal", fake, token=fake)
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
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    rc = cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


@pytest.mark.parametrize("sub", ["emergency-unlock", "disable-login"])
def test_break_glass_clear_brings_login_back_with_the_database_up(enterprise_env, monkeypatch, capsys, sub):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", sub, "--yes"])
    assert rc == 0, err
    assert policy.get_toggles()["multiuser_login"] is False                  # the overlay is on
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
    real_queue = cli._queue_enterprise_event

    def boom(*_a, **_k):
        raise RuntimeError("the event append failed")

    monkeypatch.setattr(cli, "_queue_enterprise_event", boom)
    with pytest.raises(RuntimeError):
        _run_cli(monkeypatch, capsys, ["enterprise", "rotate-master-key", "--yes"])
    assert _key_text() == before and not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("siem_webhook_secret") == "whsec-2"
    monkeypatch.setattr(cli, "_queue_enterprise_event", real_queue)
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
