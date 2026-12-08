"""Root's policy commands during break-glass, and when the last known network policy is written (RG-001, RG-033).

- RG-001: `enable-local-accounts`, `devices`, `clear-allowlist` and `policy set admins_local_only` run while
  break-glass is on with the database up: the stored policy keeps multi-user login and RBAC on, so `break-glass clear`
  brings them back. `save_policy` refuses a policy that holds the overlay (login or RBAC off where the stored one has
  it on) while break-glass is on.
- RG-033: `save_policy(tx=...)` leaves network-lkg.xml alone (the caller writes it after its commit), so a rolled-back
  save leaves the previous file; a restore rewrites it from the policy then in force.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import cli, config, pairing, helper as setup_helper
from spoolwarden import apply
from spoolwarden.enterprise import db_cli, policy, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import break_glass, network_lkg
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import policy as policy_repo
from spoolwarden.enterprise.store.types import RestoreResult

ADMIN_PW = "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


def _login_and_rbac_on(**network) -> None:
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy(apply_break_glass=False)
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True})
    pol["network"].update(network)
    policy.save_policy(pol)


def _stored_toggles() -> dict:
    with get_store("helper").read.helper() as tx:
        rec = policy_repo.current(tx)
    assert rec is not None
    raw = policy.load_policy(apply_break_glass=False)["toggles"]
    return {"multiuser_login": raw["multiuser_login"], "rbac": raw["rbac"],
            "typed_on": sorted(k for k in ("multiuser_login", "rbac") if k in rec.toggles_on)}


# ---------------------------------------------------------------- RG-001


def test_rg001_the_proof_sequence_cannot_store_the_overlay():
    """A-100's proof, the four lines the command line ran: load_policy(tx) under break-glass, set local_accounts,
    save_policy, then break-glass clear. Before: the stored policy came out with multi-user login and RBAC off."""
    _login_and_rbac_on()
    assert _stored_toggles() == {"multiuser_login": True, "rbac": True, "typed_on": ["multiuser_login", "rbac"]}
    break_glass.set_login_off(reason="administrators locked out", actor="pytest")
    with pytest.raises(policy.PolicyError, match="overlay"):
        with get_store("helper").write.helper() as tx:
            pol = policy.load_policy(tx=tx)
            pol["toggles"]["local_accounts"] = True
            policy.save_policy(pol, tx=tx)
    assert break_glass.clear(actor="pytest") is True
    assert break_glass.is_active() is False
    assert _stored_toggles() == {"multiuser_login": True, "rbac": True, "typed_on": ["multiuser_login", "rbac"]}


@pytest.mark.parametrize("argv", [
    ["enterprise", "enable-local-accounts", "--yes"],
    ["enterprise", "devices", "--legacy", "allow"],
    ["enterprise", "clear-allowlist", "--yes"],
    ["enterprise", "policy", "set", "admins_local_only", "off", "--yes"],
], ids=["enable-local-accounts", "devices", "clear-allowlist", "policy-set"])
def test_rg001_root_policy_commands_during_break_glass_keep_login_and_rbac(argv, capsys):
    """Before: each command saved the toggles load_policy had overlaid, so after `break-glass clear` the Hub ran with
    no multi-user sign-in and no role checks."""
    _login_and_rbac_on(admin_allowlist=["10.9.0.0/16"])
    break_glass.set_login_off(reason="administrators locked out", actor="pytest")
    assert policy.get_toggles()["multiuser_login"] is False                        # the overlay is on
    rc = cli.main(list(argv))
    err = capsys.readouterr().err
    assert rc == 0, err
    assert break_glass.clear(actor="pytest") is True
    assert _stored_toggles() == {"multiuser_login": True, "rbac": True, "typed_on": ["multiuser_login", "rbac"]}
    toggles = policy.get_toggles()
    assert toggles["multiuser_login"] is True and toggles["rbac"] is True


def test_rg001_egress_change_during_break_glass_keeps_login_and_rbac(monkeypatch, capsys):
    _login_and_rbac_on()
    monkeypatch.setattr(apply, "refresh_enterprise_egress", lambda: False)
    break_glass.set_login_off(reason="administrators locked out", actor="pytest")
    assert cli.main(["enterprise", "egress", "--proxy", "192.0.2.1:3128"]) == 0, capsys.readouterr().err
    break_glass.clear(actor="pytest")
    assert _stored_toggles()["typed_on"] == ["multiuser_login", "rbac"]
    assert policy.load_policy()["network"]["egress_proxy"] == "192.0.2.1:3128"


def test_rg001_save_policy_refuses_the_overlay_only_while_break_glass_is_on():
    _login_and_rbac_on()
    pol = policy.load_policy(apply_break_glass=False)
    pol["toggles"]["rbac"] = False
    break_glass.set_login_off(reason="test", actor="pytest")
    with pytest.raises(policy.PolicyError, match="rbac"):
        policy.save_policy(pol)
    assert _stored_toggles()["rbac"] is True
    keep = policy.load_policy(apply_break_glass=False)
    keep["password"]["min_length"] = 14
    policy.save_policy(keep)                                    # a save that keeps the stored toggles goes through
    assert policy.load_policy(apply_break_glass=False)["password"]["min_length"] == 14
    break_glass.clear(actor="pytest")
    policy.save_policy(pol)                                     # without break-glass the same change is a choice
    assert _stored_toggles()["rbac"] is False


# ---------------------------------------------------------------- RG-033


def test_rg033_a_rolled_back_save_leaves_the_last_known_network_policy():
    """Before: save_policy(tx=...) wrote network-lkg.xml before the caller's transaction committed, so a rollback
    left a network policy that was never saved."""
    _login_and_rbac_on(admin_allowlist=["10.9.0.0/16"])
    assert network_lkg.read()["admin_allowlist"] == ["10.9.0.0/16"]
    with pytest.raises(RuntimeError, match="abort"):
        with get_store("helper").write.helper() as tx:
            pol = policy.load_policy(tx=tx, apply_break_glass=False)
            pol["network"]["admin_allowlist"] = ["192.0.2.0/24"]
            policy.save_policy(pol, tx=tx)
            raise RuntimeError("abort")
    assert policy.load_policy(apply_break_glass=False)["network"]["admin_allowlist"] == ["10.9.0.0/16"]
    assert network_lkg.read()["admin_allowlist"] == ["10.9.0.0/16"]


def test_rg033_a_command_line_save_writes_the_file_after_its_commit(capsys):
    _login_and_rbac_on(admin_allowlist=["10.9.0.0/16"])
    assert cli.main(["enterprise", "clear-allowlist", "--yes"]) == 0, capsys.readouterr().err
    assert network_lkg.read()["admin_allowlist"] == []


def test_rg033_a_disaster_restore_rewrites_the_last_known_network_policy(monkeypatch, tmp_path):
    """Before: nothing rewrote network-lkg.xml after a restore, so the file kept the network policy of the database
    the restore replaced (or stayed missing)."""
    from spoolwarden.enterprise.store import restore

    _login_and_rbac_on(admin_allowlist=["10.9.0.0/16"], trusted_proxies=["10.0.0.0/8"])
    network_lkg.lkg_path().unlink()
    dump = tmp_path / "enterprise.dump"
    dump.write_bytes(b"dump")
    monkeypatch.setattr(restore, "run", lambda *a, **k: RestoreResult(ok=True, mode="disaster", restore_id="r-1"))
    args = SimpleNamespace(dump=str(dump), allow_wider=False, resume=False, abandon=False, disaster=True, yes=True)
    assert db_cli._cmd_db_restore(args, confirm=lambda *a, **k: None, err_line=print) == 0
    assert network_lkg.read() == {"mtls_enabled": False, "admin_allowlist": ["10.9.0.0/16"],
                                  "trusted_proxies": ["10.0.0.0/8"]}
    assert Path(network_lkg.lkg_path()).is_file()
