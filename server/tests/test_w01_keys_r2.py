"""A missing or damaged master key, second round (D820): an import keeps what either key opens, a key that cannot be
used or opens nothing has a named way on, and nothing makes another key without the typed word."""
import base64
from types import SimpleNamespace

import pytest

from spoolwarden import apply, cli, cli_credentials, datastore_mode, enterprise_removal, hostlayout, output, status
from spoolwarden.apply import systemd_units
from spoolwarden.cli import cmd_datastore, cmd_enterprise, context, enterprise_ops
from spoolwarden.enterprise import acme_client, secrets_store, users
from spoolwarden.enterprise import store as store_package
from spoolwarden.enterprise.store.repos import forms
from test_w01_cli_credentials import posix
from test_w01_key_anew import (CONFIG, PLAIN, STORES, _lose, _read, _rotation, _run, _values, hub as _sealed,
                               enterprise_env as _env)  # noqa: F401 - fixtures
from test_w01_keys import fake_creds as _fake_creds, hub as _bare  # noqa: F401 - fixtures

enterprise_env = _env       # the fixtures, under names of their own
sealed = _sealed            # a Hub with one sealed value of every kind
bare = _bare                # a Hub folder with no database and no key
fake_creds = _fake_creds    # systemd-creds as a stand-in
GARBAGE = b"not a key"      # what a damaged key file holds
DOWN = "start PostgreSQL"   # the advice for a database that does not answer


@pytest.fixture(autouse=True)
def _own_credstore(tmp_path, monkeypatch):
    """No test reads the box's own credential folder."""
    monkeypatch.setenv("SPOOLWARDEN_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.delenv("SPOOLWARDEN_KEY_MODE", raising=False)
    monkeypatch.delenv(cli_credentials.FILE_MISSING_ENV, raising=False)


def _config(name: str) -> str | None:
    """A sign-in or integration secret, opened."""
    return secrets_store.get_config_secret(name)


def _damage() -> None:
    secrets_store._master_key_path().write_bytes(GARBAGE)


def _kept_files() -> list[bytes]:
    path = secrets_store._master_key_path()
    return [p.read_bytes() for p in path.parent.glob(f"{path.name}.unusable*")]


def _all_readable(text: str = PLAIN) -> None:
    assert all(_config(name) == text + name for name in CONFIG)
    assert all(_read(store) == text + store for store in STORES)


def _keys_of(rows) -> list[str]:
    return [row["key"] for row in rows]


@pytest.mark.parametrize("left", [0, 1])
def test_all_entered_again_then_the_old_key_loses_nothing(sealed, left):
    _lose()
    assert _run() == 0
    for name in CONFIG:
        users.set_secret(name, "again-" + name)
    acme_client._store_account_key("again", directory_url="https://ca.example", account_url="")
    with store_package.get("helper").write.helper() as tx:
        for store in STORES[left:]:
            forms.Sealed(store).put(tx, "main", "again-" + store, actor="test")
    secrets_store.install_kek(sealed.old)
    assert all(_config(name) == "again-" + name for name in CONFIG)
    assert all(_read(store) == (PLAIN if store in STORES[:left] else "again-") + store for store in STORES)


def test_a_set_aside_value_the_key_in_use_opens_survives_another_key(sealed):
    _lose()
    assert _run() == 0
    secrets_store._write_root_file(secrets_store._master_key_path(), base64.b64encode(sealed.old), 0o640)
    assert "hub.secrets-openable" in _keys_of(secrets_store_rows())      # put back by hand: still set aside, said
    secrets_store.install_kek(b"z" * 32)
    _all_readable()


def secrets_store_rows() -> list[dict]:
    from spoolwarden.enterprise import key_anew
    with pytest.MonkeyPatch.context() as patch:    # a Windows Hub counts nothing: count as a Linux one does
        patch.setattr(datastore_mode, "windows", lambda: False)
        return key_anew.status_rows()


def test_a_damaged_key_is_named_and_key_import_replaces_it_and_keeps_the_file(sealed):
    _damage()
    with pytest.raises(secrets_store.KeyLost, match="cannot be used") as refused:
        secrets_store.check_may_make_key()
    assert "key-import" in str(refused.value) and "key-start-anew" in str(refused.value)
    rows = secrets_store_rows()
    assert rows[0]["key"] == "hub.master-key" and "will not start again" in rows[0]["text"]
    secrets_store.install_kek(sealed.old)
    assert _kept_files() == [GARBAGE]
    _all_readable()


def test_a_damaged_key_is_started_anew_after_the_word(sealed):
    _damage()
    assert _run() == 0
    assert _kept_files() == [GARBAGE]
    assert secrets_store._load_or_create_kek(create=False) != sealed.old
    assert all(secrets_store.set_aside(v) for v in _values().values())


def test_a_damaged_key_stays_where_it_is_without_the_word(sealed, monkeypatch):
    _damage()
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")
    assert _run() != 0
    assert secrets_store._master_key_path().read_bytes() == GARBAGE and not _kept_files()


def test_an_import_that_fails_leaves_the_damaged_key_in_place(sealed, monkeypatch):
    _damage()

    def broken(_kek):
        raise secrets_store.SecretsError("no database")
    monkeypatch.setattr(secrets_store, "_reseal_for", broken)
    with pytest.raises(secrets_store.SecretsError):
        secrets_store.install_kek(sealed.old)
    assert secrets_store._master_key_path().read_bytes() == GARBAGE and not _kept_files()


@pytest.mark.parametrize("held", [b"", b"FAKECRED:not a key"])
def test_a_credential_that_holds_no_key_is_replaced_by_the_import(bare, fake_creds, held):
    path = secrets_store.credential_path()
    path.write_bytes(held)
    with pytest.raises(secrets_store.KeyLost, match="cannot be used"):
        secrets_store.check_may_make_key(root=bare / "root")
    secrets_store.install_kek(b"k" * 32)
    assert secrets_store._load_or_create_kek(create=False) == b"k" * 32
    assert [p.read_bytes() for p in path.parent.glob(f"{path.name}.unusable*")] == [held]


def test_a_key_taken_away_from_an_apply_that_was_given_it_is_written_back(bare, fake_creds, monkeypatch):
    given = bare / "given"      # the credential folder of the running apply
    given.mkdir()
    (given / secrets_store.CREDENTIAL_NAME).write_bytes(base64.b64encode(b"g" * 32))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(given))
    assert secrets_store.use_credential() is True
    assert secrets_store.credential_path().read_bytes() == b"FAKECRED:" + base64.b64encode(b"g" * 32) + b"\n"


def _own_server(monkeypatch) -> None:
    """HOME with database.xml: the Hub's store refuses until Enterprise is on."""
    monkeypatch.setattr(datastore_mode, "read_mode", lambda *a: SimpleNamespace(mode=datastore_mode.HOME))

    def refused(*_a, **_k):
        raise RuntimeError("the mode guard refuses")
    monkeypatch.setattr(store_package, "get", refused)


def test_a_home_hub_with_its_own_server_and_nothing_sealed_makes_its_first_key(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    _own_server(monkeypatch)
    assert secrets_store._sealed_in_database() == 0
    assert secrets_store.ensure_key_file() is True


def test_a_home_hub_whose_own_server_holds_sealed_values_makes_none(sealed, monkeypatch):
    _lose()
    secrets_store.web_key_path().unlink(missing_ok=True)
    with monkeypatch.context() as patch:
        _own_server(patch)
        with pytest.raises(secrets_store.KeyLost, match=f"holds {len(CONFIG) + len(STORES) + 1} value"):
            secrets_store.ensure_key_file()
        assert secrets_store.install_kek(sealed.old) == "file"
    _all_readable()


def test_a_key_that_opens_nothing_is_said_and_handled_by_both_commands(sealed, capsys):
    other = b"o" * 32       # what an older release made in place of the lost key
    secrets_store._write_root_file(secrets_store._master_key_path(), base64.b64encode(other), 0o640)
    users.set_secret("ldap_bind_pw", "entered again")
    (row,) = secrets_store_rows()
    assert row["key"] == "hub.secrets-unopened" and str(len(CONFIG) + len(STORES) - 1) in row["text"]      # one was entered again
    assert "key-import" in row["fix"] and "key-start-anew" in row["fix"]
    assert _run() == 0
    assert secrets_store._load_or_create_kek(create=False) == other      # the key stays
    assert _config("ldap_bind_pw") == "entered again" and _read("S04") is None
    assert "key-import" in capsys.readouterr().out
    assert _run() == 1                                                   # nothing is left to set aside
    secrets_store.install_kek(sealed.old)
    assert _config("ldap_bind_pw") == "entered again" and _read("S04") == PLAIN + "S04"
    assert secrets_store_rows() == []


def _migrate(resume: bool = False) -> int:
    return cmd_datastore._migrate(SimpleNamespace(abandon=False, resume=resume, resolve=None, keep=None, row=None,
                                                  yes=True))


@pytest.mark.parametrize("resume", [False, True])
def test_datastore_migrate_checks_the_key_before_the_first_change(bare, monkeypatch, capsys, resume):
    secrets_store._write_root_file(secrets_store.web_key_path(), b"x", 0o600)
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(enterprise_removal, "settle", lambda: pytest.fail("the move went on"))
    assert _migrate(resume) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "key-import" in err and "Nothing was changed" in err and ("--abandon" in err) == resume


def test_status_says_a_hub_without_its_credential_will_not_start_again(sealed, monkeypatch):
    _lose()
    monkeypatch.setattr(secrets_store, "_is_root", lambda: False)     # status, run as the Hub's account
    monkeypatch.setenv("SPOOLWARDEN_KEY_MODE", "credential")
    monkeypatch.setattr(status.modules, "enabled", lambda _cfg: ["enterprise"])
    (row,) = [r for r in status.enterprise_db_rows({}) if r.key == "hub.master-key"]
    assert row.state == status.FAIL and "will not start again" in row.text and "key-import" in row.fix


def _rotate() -> int:
    return cmd_enterprise._rotate_master_key(SimpleNamespace(yes=True), users)


def test_rotate_with_a_lost_key_names_the_way_on(sealed, capsys):
    _lose()
    assert _rotate() == output.FAILED
    assert "key-start-anew" in capsys.readouterr().err and not secrets_store.key_here()


def test_rotate_ends_a_cut_rotation_and_rotates(sealed):
    _rotation()
    assert _rotate() == 0
    assert not secrets_store._new_master_key_path().exists()
    _all_readable()


def test_key_mode_names_no_key_file_that_is_not_there(bare, capsys):
    args = SimpleNamespace(mode=None)
    assert enterprise_ops._enterprise_key_mode(args, secrets_store) == 0
    assert "no enterprise master key yet" in capsys.readouterr().out
    secrets_store._write_root_file(secrets_store._master_key_path(), b"", 0o640)
    assert enterprise_ops._enterprise_key_mode(args, secrets_store) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "is missing" in out and "key-import" in out and "is the key file" not in out


def test_start_anew_without_a_terminal_offers_no_yes(sealed, monkeypatch, capsys):
    _lose()
    monkeypatch.setattr(context, "_invoked", ["enterprise", "key-start-anew"])
    monkeypatch.setattr(output, "terminal", lambda: False)
    assert _run() == output.USAGE
    err = capsys.readouterr().err
    assert "terminal" in err and "--yes" not in err and "key-start-anew" in err


def _unit_without_a_database_file(monkeypatch) -> dict:
    """cli_credentials run on a unit that is given a database file that is not there; what the command gets."""
    got: dict = {}
    monkeypatch.setattr(cli_credentials, "unit_text",
                        lambda: "[Service]\nLoadCredential=db_service_r.pass:/nonexistent/service_r.pass\n")
    monkeypatch.setattr(cli_credentials, "_sign_in", lambda: "password")
    monkeypatch.setattr(cli_credentials.os, "execvpe", lambda _file, _argv, env: got.update(env))
    cli_credentials.main(["nobody", "--", "true"])
    return got


@posix
def test_a_missing_database_file_is_not_called_a_database_that_is_down(sealed, monkeypatch, capsys):
    env = _unit_without_a_database_file(monkeypatch)
    assert env[cli_credentials.FILE_MISSING_ENV] == "1"
    monkeypatch.setenv(cli_credentials.FILE_MISSING_ENV, "1")
    capsys.readouterr()
    assert cli._database_unreachable(OSError()) == output.FAILED
    err = " ".join(capsys.readouterr().err.split())
    assert "good copy" in err and DOWN not in err
    monkeypatch.setattr(status.modules, "enabled", lambda _cfg: ["enterprise"])
    (row,) = [r for r in status.enterprise_db_rows({}) if r.key == "hub.enterprise-db"]
    assert "good copy" in row.fix and DOWN not in row.fix


@pytest.mark.parametrize("web", [False, True])
def test_the_key_restart_names_the_web_unit_only_where_there_is_one(bare, monkeypatch, web):
    secrets_store._write_root_file(secrets_store._master_key_path(), base64.b64encode(b"k" * 32), 0o640)
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: False)
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    if web:
        unit = bare / "root" / "etc" / "systemd" / "system" / systemd_units.WEB_UNIT
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\n")
    ran: list = []      # commands the refresh ran
    apply.refresh_enterprise_key_mode(run=ran.append, root=bare / "root")
    (restart,) = [c for c in ran if "try-restart" in c]
    assert hostlayout.HUB_UNIT in restart and (systemd_units.WEB_UNIT in restart) == web


def test_a_rotation_says_nothing_of_a_web_unit_that_is_not_there(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cmd_enterprise.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cmd_enterprise.shutil, "which", lambda _n: "/bin/systemctl")
    monkeypatch.setattr(cmd_enterprise.hostlayout, "SYSTEMD_DIR", str(tmp_path))

    def unknown(*_a, **_k):
        raise cmd_enterprise.subprocess.CalledProcessError(5, "systemctl")
    monkeypatch.setattr(cmd_enterprise.subprocess, "run", unknown)
    assert cmd_enterprise._restart_web_for_its_key() is False
    assert "Restart" not in capsys.readouterr().err
