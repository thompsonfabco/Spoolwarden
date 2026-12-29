"""A missing key is said, never replaced, and stops only what needs it (D778, F110 and F111).

F110: every place that can make a master key makes one only where none was ever made. F111: a command gets the
credentials that are there; each one that is not is named on stderr with what helps.
"""
import base64
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import apply, cli_credentials, config, hostlayout
from spoolwarden.apply import systemd_units
from spoolwarden.cli import enterprise_ops
from spoolwarden.enterprise import secrets_store, users
from test_enterprise_root_proof_and_files import enterprise_env as _enterprise_env  # noqa: F401 - a Hub with a database
from test_w01_cli_credentials import _hub_unit, posix

enterprise_env = _enterprise_env    # the fixture, under its own name
HUB = hostlayout.HUB_UNIT           # the unit that gets the keys


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A Hub folder of its own with no database, no key and no unit; `root` holds its unit files."""
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    for var, name in (("SPOOLWARDEN_ETC", "etc"), ("SPOOLWARDEN_STATE", "state"),
                      ("SPOOLWARDEN_CREDSTORE", "credstore")):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(var, str(tmp_path / name))
    (tmp_path / "root").mkdir()
    return tmp_path


@pytest.fixture
def fake_creds(monkeypatch):
    """systemd-creds as a stand-in: root, on a host whose systemd loads encrypted credentials."""
    def fake(args, data=None):
        if args[0] == "encrypt":
            return b"FAKECRED:" + data
        return Path(args[2]).read_bytes()[len(b"FAKECRED:"):]
    monkeypatch.setattr(secrets_store, "_systemd_creds", fake)
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: True)


def _dropin(root: Path) -> None:
    path = root / systemd_units.ENTERPRISE_KEY_DROPIN.format(unit=HUB).lstrip("/")
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\n")


def _put(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _database_down(monkeypatch):
    def down():
        raise OSError("no answer")
    monkeypatch.setattr(secrets_store, "_sealed_in_database", down)


# what shows that a key was made, or keeps it from being known: how to set it up, and what the refusal says
EVIDENCE = {
    "web key": (lambda hub, mp: _put(secrets_store.web_key_path()), "one was made before"),
    "web credential": (lambda hub, mp: _put(secrets_store.web_credential_path()), "one was made before"),
    "unfinished rotation": (lambda hub, mp: _put(secrets_store._new_master_key_path()), "key rotation is unfinished"),
    "empty key file": (lambda hub, mp: _put(secrets_store._master_key_path(), b""), "one was made before"),
    "sealed value": (lambda hub, mp: mp.setattr(secrets_store, "_sealed_in_database", lambda: 2),
                     "holds 2 value(s) sealed with it"),
    "database down": (lambda hub, mp: _database_down(mp), "cannot be told"),
}

# every place that can make a master key
MAKERS = {
    "apply, file mode": secrets_store.ensure_key_file,
    "apply, credential mode": secrets_store.use_credential,
    "saving a secret": lambda: secrets_store.encrypt_secret("ldap_bind_pw", "x"),
    "rotation": secrets_store.prepare_new_kek,
    "rotation of a mapping": lambda: secrets_store.rotate_master_key({}),
}


def _keys() -> list[Path]:
    return [p for p in (secrets_store._master_key_path(), secrets_store.credential_path())
            if p.exists() and p.stat().st_size]


@pytest.mark.parametrize("maker", MAKERS)
@pytest.mark.parametrize("evidence", EVIDENCE)
def test_no_key_is_made_where_one_was_made_before_or_that_cannot_be_known(hub, fake_creds, monkeypatch, maker,
                                                                         evidence):
    set_up, said = EVIDENCE[evidence]
    set_up(hub, monkeypatch)
    # ensure_key_file leaves an unfinished rotation to the rotation itself
    if maker == "apply, file mode" and evidence == "unfinished rotation":
        assert secrets_store.ensure_key_file() is False
    else:
        with pytest.raises(secrets_store.SecretsError) as refused:
            MAKERS[maker]()
        if evidence != "unfinished rotation":
            assert said in str(refused.value) and "key-import" in str(refused.value)
    assert not _keys()


@pytest.mark.parametrize("maker", MAKERS)
def test_a_truly_new_hub_gets_its_key_without_a_question(hub, fake_creds, maker):
    MAKERS[maker]()
    assert _keys() or maker == "rotation" and secrets_store._new_master_key_path().exists()


def test_a_unit_set_up_for_the_key_shows_that_one_was_made(hub):
    secrets_store.check_may_make_key(root=hub / "root")
    _dropin(hub / "root")
    with pytest.raises(secrets_store.KeyLost, match="a unit is set up to be given it"):
        secrets_store.check_may_make_key(root=hub / "root")
    _put(secrets_store._master_key_path(), base64.b64encode(b"k" * 32))
    secrets_store.check_may_make_key(root=hub / "root")      # it is there: nothing to make


def test_the_refusal_says_what_is_lost(hub):
    _put(secrets_store.web_key_path())
    with pytest.raises(secrets_store.KeyLost) as refused:
        secrets_store.ensure_key_file()
    for lost in ("sign-in and integration secrets", "certificate authority account", "printer access codes",
                 "unused pairing codes"):
        assert lost in str(refused.value)
    way = str(refused.value)
    assert way.index("key-import") < way.index("key-start-anew") and "entered again" in way


@posix
def test_apply_stops_before_it_changes_anything(hub, monkeypatch, capsys):
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)     # a real run, not a dry one
    _dropin(hub / "root")
    before = sorted(hub.rglob("*"))
    ran = []    # commands the apply would have run
    monkeypatch.setattr(apply.executor.demo, "stop", lambda: pytest.fail("apply went on"))
    with pytest.raises(apply.ApplyError, match="master key is missing"):
        apply.execute([apply.Action("enterprise_deps"), apply.Action("enterprise_key_mode")], run=ran.append,
                      root=hub / "root")
    assert not ran and sorted(hub.rglob("*")) == before
    out = capsys.readouterr().out
    assert "key-import" in out and "FAIL enterprise_key_mode" in out


def test_key_mode_and_the_units_are_left_alone_when_the_key_is_lost(hub, monkeypatch, capsys):
    _dropin(hub / "root")
    ran = []    # commands the refresh would have run
    with pytest.raises(apply.ApplyError, match="key-import"):
        apply.refresh_enterprise_key_mode(run=ran.append, root=hub / "root")
    assert not ran and (hub / "root" / "etc").exists() and not _keys()


def test_the_key_mode_command_writes_no_switch_when_the_key_is_lost(hub, monkeypatch):
    _put(secrets_store.web_key_path())
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda *a: None)
    monkeypatch.setattr(apply, "refresh_enterprise_key_mode", lambda **k: pytest.fail("the units were written"))
    assert enterprise_ops._enterprise_key_mode(SimpleNamespace(mode="file"), secrets_store) == 1
    assert not secrets_store._key_mode_path().exists()


def test_the_database_shows_a_sealed_value(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    assert secrets_store._sealed_in_database() == 0
    users.set_secret("ldap_bind_pw", "bind-pw-11")       # a new Hub: the key is made here
    assert secrets_store._sealed_in_database() == 1
    secrets_store._master_key_path().unlink()
    secrets_store.web_key_path().unlink(missing_ok=True)
    with pytest.raises(secrets_store.KeyLost, match="holds 1 value"):
        secrets_store.ensure_key_file()
    assert not secrets_store._master_key_path().exists()


def test_a_database_with_nothing_sealed_lets_the_key_be_made(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    assert secrets_store.ensure_key_file() is True


def _rotation() -> None:
    """A rotation that broke off: the new key waits beside the old one."""
    _put(secrets_store._new_master_key_path(), base64.b64encode(b"n" * 32))


def test_a_lost_key_with_an_unfinished_rotation_keeps_the_new_one_and_takes_the_old(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    users.set_secret("ldap_bind_pw", "bind-pw-11")
    kept = secrets_store._load_or_create_kek(create=False)     # the key the row is sealed with
    _rotation()
    secrets_store._master_key_path().unlink()
    with pytest.raises(secrets_store.SecretsError, match="key-import"):
        secrets_store.finish_key_rotation(committed=False)
    assert secrets_store._new_master_key_path().exists()
    secrets_store.install_kek(kept)
    assert secrets_store._load_or_create_kek(create=False) == kept
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-pw-11"


def test_a_lost_key_with_an_unfinished_rotation_and_nothing_sealed_keeps_the_new_one(enterprise_env, monkeypatch):
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    _rotation()
    with pytest.raises(secrets_store.KeyLost):
        secrets_store.finish_key_rotation(committed=False)
    assert secrets_store._new_master_key_path().exists() and not secrets_store._master_key_path().exists()


# ---------------------------------------------------------------- F111: a command gets what is there

FILES = {"cert": ["enterprise_master_key", "db_r.crt", "db_r.key", "db_w.crt", "db_w.key"],     # per sign-in method
         "scram-sha-256": ["enterprise_master_key", "db_r.pass", "db_w.pass"]}
COMMANDS = (["status"], ["help"], ["port"], ["printer", "list"])     # everyday commands
WAY = {"enterprise_master_key": "key-import FILE", "other": "put a good copy of the file back"}  # the fix per file


def _unit(hub, auth):
    """The Hub's unit with every source moved into `hub`, each file written; {name: path}."""
    paths = {}
    lines = []
    for line in _hub_unit(auth).splitlines():
        key, _eq, value = line.partition("=")
        if key.startswith("LoadCredential"):
            name, _colon, _path = value.partition(":")
            paths[name] = hub / "keys" / name
            _put(paths[name], name.encode())
            line = f"{key.replace('Encrypted', '')}={name}:{paths[name]}"
        lines.append(line)
    return "\n".join(lines), paths


def _database_xml(auth):
    _put(config.paths().etc / "enterprise" / "database.xml",
         f'<database><server mode="remote" auth="{auth}"/></database>'.encode())


def _run(monkeypatch, text, command):
    """The helper on `text`: (the files it mounts, the command and environment it execs)."""
    got = {}    # what was mounted and run
    monkeypatch.setattr(cli_credentials, "unit_text", lambda *_unit: text)
    monkeypatch.setattr(cli_credentials, "mount_credentials",
                        lambda files, uid, gid: got.update(files=files) or Path("/run/x"))
    monkeypatch.setattr(os, "execvpe", lambda file, argv, env: got.update(argv=argv, env=env))
    cli_credentials.main(["daemon", "--", *command])
    return got


@posix
@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
@pytest.mark.parametrize("auth,gone", [(auth, name) for auth, names in FILES.items() for name in names])
def test_one_file_away_is_named_once_and_the_command_gets_the_rest(hub, monkeypatch, capsys, auth, gone, command):
    text, paths = _unit(hub, auth)
    _database_xml(auth)
    paths[gone].unlink()
    got = _run(monkeypatch, text, command)
    err = capsys.readouterr().err
    assert got["argv"] == command and set(got["files"]) == set(FILES[auth]) - {gone}
    assert err.count(str(paths[gone])) == 1 and err.count("Warning:") == 1 and err.count("Fix:") == 1
    assert WAY.get(gone, WAY["other"]) in err


@posix
def test_all_files_away_still_runs_the_command_with_one_fix_for_each_kind(hub, monkeypatch, capsys):
    text, paths = _unit(hub, "cert")
    for path in paths.values():
        path.unlink()
    got = _run(monkeypatch, text, ["status"])
    err = capsys.readouterr().err
    assert got["argv"] == ["status"] and "files" not in got and err.count("Warning:") == 5 and err.count("Fix:") == 2


@posix
@pytest.mark.parametrize("auth,other", [("cert", "scram-sha-256"), ("scram-sha-256", "cert")])
def test_a_file_the_settings_no_longer_want_is_mended_by_apply(hub, monkeypatch, capsys, auth, other):
    text, paths = _unit(hub, auth)
    _database_xml(other)
    paths["db_w.crt" if auth == "cert" else "db_w.pass"].unlink()
    _run(monkeypatch, text, ["status"])
    assert "Fix: sudo spoolwarden modules apply" in capsys.readouterr().err


@posix
def test_a_credential_gone_while_the_key_file_is_there_is_mended_by_apply(hub, monkeypatch, capsys):
    text, paths = _unit(hub, "cert")
    text = text.replace("LoadCredential=enterprise_master_key", "LoadCredentialEncrypted=enterprise_master_key")
    monkeypatch.setattr(cli_credentials, "_decrypt", lambda name, path: b"k")
    _put(config.paths().etc / "enterprise" / "master.key")
    paths["enterprise_master_key"].unlink()
    got = _run(monkeypatch, text, ["status"])
    assert "Fix: sudo spoolwarden modules apply" in capsys.readouterr().err
    assert cli_credentials._MODE_ENV not in got["env"]


@posix
def test_a_command_without_the_credential_looks_for_no_key_file_and_makes_none(hub, monkeypatch, capsys):
    text, paths = _unit(hub, "cert")
    text = text.replace("LoadCredential=enterprise_master_key", "LoadCredentialEncrypted=enterprise_master_key")
    monkeypatch.setattr(cli_credentials, "_decrypt", lambda name, path: b"k")
    paths["enterprise_master_key"].unlink()
    got = _run(monkeypatch, text, ["pair"])
    assert got["env"][secrets_store.MODE_ENV] == "credential" and cli_credentials._MODE_ENV == secrets_store.MODE_ENV


@posix
def test_an_unknown_line_shows_no_value_and_a_condition_is_not_one(hub, monkeypatch, capsys):
    text, paths = _unit(hub, "cert")
    text += (f"\n# /etc/systemd/system/{HUB}.d/90-own.conf\n[Unit]\nConditionCredential=a\n"
             "AssertCredential=b\n[Service]\nSetCredentialEncrypted=c:s3cret\nSetCredential=s3cret\n")
    got = _run(monkeypatch, text, ["status"])
    err = capsys.readouterr().err
    assert set(got["files"]) == set(paths) and "s3cret" not in err and err.count("Warning:") == 2
    assert err.count("90-own.conf") >= 2 and "daemon-reload" in err
