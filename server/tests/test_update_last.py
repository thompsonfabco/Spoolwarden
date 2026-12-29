"""The last small faults around the update (D1117): a database server newer than the Hub's pg_dump, the Hub's groups for
a discard, a missing right said in words, a printer that blocks named, and the count of repointed printers."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from spoolwarden import config, update_preflight, updates, work_admission
from spoolwarden.enterprise.store import conninfo, migrate, server_ca
from spoolwarden.enterprise.store.errors import RightMissing
from spoolwarden.enterprise.store.restore import models
from test_w01_remote_ca import ADDRESS, pki, server    # noqa: F401 - a PostgreSQL that speaks TLS
from test_w01_held_update import wheel    # noqa: F401 - the fixture

_ROOT = Path(__file__).resolve().parents[2]    # the checkout
_TEXT = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8")    # the installer


def _remote_hub(pki, port: int) -> None:
    """database.xml of a remote server as 0.8.2 left it: the CA file it names, and no copy of the program's own."""
    etc = config.paths().etc
    (etc / "enterprise").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pki.server["ca"], etc / "ca-named.pem")
    roles = " ".join(f'{key}="{role}"' for key, role in conninfo.DEFAULT_ROLES.items())
    (etc / "enterprise" / "database.xml").write_text(
        f'<enterprise-database version="1"><server mode="remote" host="pg.remote.test" hostaddr="{ADDRESS}" '
        f'port="{port}" dbname="sw" sslmode="verify-full" sslrootcert="{(etc / "ca-named.pem").as_posix()}" '
        f'auth="cert" credentials_dir="{etc.as_posix()}"/><roles {roles}/></enterprise-database>', encoding="utf-8")


@pytest.fixture
def client(monkeypatch):
    """The major version the Hub's pg_dump says it has; 0 is older than every server."""
    said = [0]
    monkeypatch.setattr(config, "files_say_enterprise_off", lambda: False)
    monkeypatch.setattr(models, "find_pg_binary", lambda tool, **kw: Path(tool))
    monkeypatch.setattr(models, "_pg_tool_major", lambda path: said[0])
    return said


@pytest.mark.skipif(os.name == "nt", reason="a remote database is a Linux Hub's")
def test_a_newer_server_is_refused_on_a_hub_without_the_copy_of_the_ca_file(pki, server, client):
    _remote_hub(pki, server)
    assert not server_ca.path().exists()
    why = models.newer_server_refusal()
    found = re.search(r"server major version (\d+)", why)
    assert found and f"postgresql-client-{found[1]}" in why and "apt.postgresql.org" in why, why
    client[0] = int(found[1])
    assert models.newer_server_refusal() == ""


@pytest.mark.skipif(os.name == "nt", reason="a remote database is a Linux Hub's")
def test_nothing_is_refused_where_no_migration_is_due(pki, server, client, pg_cluster):
    _remote_hub(pki, server)

    def owner(sql: str) -> None:
        import psycopg

        with psycopg.connect(host="pg.remote.test", hostaddr=ADDRESS, port=server, dbname="sw", user="postgres",
                             sslmode="verify-full", sslrootcert=str(pki.server["ca"]), autocommit=True) as conn:
            conn.execute(sql)

    needs = migrate.schema_requirement()[0]
    owner("CREATE SCHEMA ops; CREATE TABLE ops.schema_state (singleton boolean, version int, compatible_from int);"
          f"INSERT INTO ops.schema_state VALUES (true, {needs}, 1); GRANT USAGE ON SCHEMA ops TO PUBLIC;"
          "GRANT SELECT ON ops.schema_state TO PUBLIC")
    try:
        assert models.newer_server_refusal() == ""
        assert models.newer_server_refusal(needs + 1) != ""    # the release that is asked about needs more
    finally:
        owner("DROP SCHEMA ops CASCADE")


@pytest.mark.parametrize("case", ["no database", "local", "off"])
def test_a_hub_without_a_server_of_its_own_is_not_asked(monkeypatch, client, case):
    etc = config.paths().etc
    if case != "no database":
        (etc / "enterprise").mkdir(parents=True, exist_ok=True)
        (etc / "enterprise" / "database.xml").write_text(
            '<enterprise-database version="1"><server mode="local" port="1"/></enterprise-database>', encoding="utf-8")
    monkeypatch.setattr(config, "files_say_enterprise_off", lambda: case == "off")
    assert models.newer_server_refusal() == ""


def test_a_check_that_fails_says_so_and_the_update_goes_on(monkeypatch, capsys):
    def broken(*_a):
        raise OSError("no answer")

    monkeypatch.setattr(models, "newer_server_refusal", broken)
    assert "pg_dump" not in (update_preflight.site(config.load(), live=False) or "")
    assert update_preflight.UNCHECKED_SERVER in capsys.readouterr().err


@pytest.mark.parametrize("older", [False, True])
def test_the_updater_refuses_it_before_an_update_and_not_on_the_way_back(monkeypatch, older):
    monkeypatch.setattr(models, "newer_server_refusal", lambda *_a: "the client is too old")
    why = update_preflight.site(config.load(), older=older, target=None, live=False)
    assert (why == "the client is too old") != older, why


@pytest.mark.skipif(os.name == "nt", reason="install.sh runs on a Linux Hub only")
@pytest.mark.parametrize("newer", [True, False])
def test_the_installer_refuses_it_before_anything_changes(tmp_path, wheel, newer):    # noqa: F811
    found = re.search(r"^refuse_old_dump_client\(\) \{\n.*?^\}\n", _TEXT, re.M | re.S)
    assert found, "the installer has no refuse_old_dump_client"
    child = tmp_path / "child.py"    # this release's code from the wheel, over a server of the case's version
    child.write_text(
        "import sys\ncode, sys.argv = sys.argv[3], ['-c', *sys.argv[4:]]\n"
        "stand = \"from spoolwarden.enterprise.store.restore import models\\n    "
        f"models.newer_server_refusal = lambda *_a: {'too old' if newer else ''!r}\\n    print(\"\n"
        "exec(code.replace('from spoolwarden.enterprise.store.restore import models\\n    print(', stand))\n",
        encoding="utf-8")
    program = tmp_path / "venv" / "bin" / "python"
    program.parent.mkdir(parents=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{child}" "$@"\n', encoding="utf-8")
    program.chmod(0o755)
    code = ('set -eu\ndie() { echo "$*" >&2; exit 1; }\nVENV="$1"; WHEEL="$2"\n' + found.group(0)
            + "refuse_old_dump_client\necho went-on\n")
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(tmp_path / "venv"), str(wheel)],
                          capture_output=True, text=True, timeout=60, check=False)
    assert (done.returncode, "went-on" in done.stdout) == ((1, False) if newer else (0, True)), done.stderr
    assert not newer or "too old. Nothing was changed" in done.stderr
    assert _TEXT.index("\nrefuse_older_release || exit 1\n") < _TEXT.index("\nrefuse_old_dump_client\n") < \
        _TEXT.index('\n[ "$MIGRATE" -ne 1 ]')


@pytest.mark.skipif(os.name == "nt", reason="root takes another account on a Linux Hub only")
@pytest.mark.parametrize("fails", [False, True])
def test_root_takes_the_database_group_for_a_local_discard_and_puts_all_back(monkeypatch, fails):
    import grp
    import pwd

    from spoolwarden import alerts_cli

    now = {"euid": 0, "egid": 0, "groups": [0, 7]}
    monkeypatch.setattr(os, "geteuid", lambda: now["euid"])
    monkeypatch.setattr(os, "getegid", lambda: now["egid"])
    monkeypatch.setattr(os, "getgroups", lambda: list(now["groups"]))
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid])
    monkeypatch.setattr(os, "seteuid", lambda v: now.update(euid=v))
    monkeypatch.setattr(os, "setegid", lambda v: now.update(egid=v))

    def setgroups(groups):
        assert now["euid"] == 0, "only root may set the groups"
        now.update(groups=list(groups))

    monkeypatch.setattr(os, "setgroups", setgroups)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: types.SimpleNamespace(pw_name=name, pw_uid=990, pw_gid=991))
    monkeypatch.setattr(grp, "getgrnam", lambda name: types.SimpleNamespace(gr_gid={"spoolwarden-db": 992}[name]))
    monkeypatch.setattr(conninfo, "load_config", lambda *a: types.SimpleNamespace(mode="local"))
    seen = None
    try:
        with alerts_cli._hub_account():
            seen = dict(now)
            if fails:
                raise KeyboardInterrupt
    except KeyboardInterrupt:
        pass
    assert seen == {"euid": 990, "egid": 991, "groups": [991, 992]}
    assert now == {"euid": 0, "egid": 0, "groups": [0, 7]}


def test_a_missing_right_is_said_in_words(monkeypatch, capsys):
    from spoolwarden import alerts_cli, rule_journal

    def refused(self):
        raise RightMissing("permission denied for table rule_cursor")

    monkeypatch.setattr(alerts_cli, "_need_root", lambda command: None)
    monkeypatch.setattr(rule_journal.RuleJournal, "overview", refused)
    assert alerts_cli.cmd_rule_queue() != 0
    said = capsys.readouterr()
    assert "rights check refused" in said.out + said.err and "rule_cursor" in said.out + said.err


def _printers(family="klipper"):
    one = types.SimpleNamespace(configured=True, family=family, name="Prn One")
    two = types.SimpleNamespace(configured=True, family=family, name="Prn Two")
    return {"1": one, "2": two}


@pytest.mark.parametrize("feature", [True, False])
def test_the_printer_that_blocks_an_update_is_named_with_what_to_do(monkeypatch, feature):
    from spoolwarden import modules

    monkeypatch.setattr(modules, "enabled", lambda cfg: {"klipper"} if feature else set())
    monkeypatch.setattr(work_admission, "_read_status", lambda: {"sampled": 100, "printers": {}})
    monkeypatch.setattr(work_admission, "_fresh", lambda *a: True)
    with pytest.raises(work_admission.PrinterBusy) as told:
        work_admission.check_idle(_printers(), now=100)
    words = str(told.value)
    assert "Prn One, Prn Two" in words and "printer forget" in words
    assert ("feature is off" in words) != feature


def test_a_named_printer_reaches_the_owner_from_the_updater(monkeypatch):
    from spoolwarden import release
    from spoolwarden.bridge import registry

    def busy(_printers):
        raise work_admission.PrinterBusy("waiting for: Prn One")

    monkeypatch.setattr(registry, "peek", lambda: {})
    monkeypatch.setattr(work_admission, "refresh", busy)
    with pytest.raises(release.ReleaseError, match="Prn One"):
        with update_preflight.admission({}, "0.9.0"):
            pass


def test_a_printer_whose_moonraker_did_not_restart_is_not_counted(monkeypatch):
    from spoolwarden import moonraker_takeover as takeover, update_migration
    from spoolwarden.bridge import registry

    printers = {pid: types.SimpleNamespace(family="klipper", name=f"Prn {pid}") for pid in ("1", "2")}
    monkeypatch.setattr(takeover, "printers_off_hub",
                        lambda cfg: [types.SimpleNamespace(printer_id=p, reason="elsewhere") for p in printers])
    monkeypatch.setattr(registry, "load", lambda: printers)
    stayed = f"On Prn 2: the setting is written, {takeover.MOONRAKER_NOT_RESTARTED}."
    monkeypatch.setattr(takeover, "point_at_hub", lambda *a, **kw: (("1", "2"), (), (stayed,)))
    said: list = []    # the lines the owner sees
    update_migration.repoint_printers(None, out=said.append)
    assert "1 printers now report to this Hub." in said and stayed in said, said


@pytest.mark.skipif(os.name == "nt", reason="install.sh runs on a Linux Hub only")
@pytest.mark.parametrize("kept, goes", [("0.9.0", False), ("0.8.0", True), (None, True)])
def test_after_uninstall_an_older_release_than_the_database_allows_is_refused(tmp_path, kept, goes):
    found = re.search(r"^refuse_older_release\(\) \{\n.*?^\}\n", _TEXT, re.M | re.S)
    authority = tmp_path / "authority"    # what a plain uninstall leaves; the program folder is gone
    authority.mkdir()
    (authority / "datastore-mode.xml").write_text("<datastore-mode><mode>ENTERPRISE_PG</mode></datastore-mode>",
                                                  encoding="utf-8")
    if kept:
        (authority / "oldest-release").write_text(kept + "\n", encoding="utf-8")
    code = ('set -eu\ndie() { echo "$*" >&2; exit 1; }\nAUTHORITY_DIR="$1"; VENV="$2"; WHEEL=spoolwarden-0.8.90-py3.whl\n'
            + found.group(0) + "refuse_older_release\necho went-on\n")
    done = subprocess.run([shutil.which("bash"), "-c", code, "bash", str(authority), str(tmp_path / "opt" / "venv")],
                          capture_output=True, text=True, timeout=60, check=False)
    assert ("went-on" in done.stdout) == goes, done.stderr
    assert goes or "oldest release this Hub's database allows" in done.stderr


@pytest.mark.skipif(os.name == "nt", reason="install.sh runs on a Linux Hub only")
def test_an_install_removes_the_oldest_release_that_uninstall_kept(tmp_path):
    lines = re.search(r'^rm -f "\$OPT/installing-release".*\n(?:rm -f .*\n)*', _TEXT, re.M).group(0)
    (tmp_path / "oldest-release").write_text("0.9.0\n", encoding="utf-8")
    subprocess.run([shutil.which("bash"), "-c", 'set -eu; OPT="$1"; AUTHORITY_DIR="$1"\n' + lines, "bash", str(tmp_path)],
                   check=True, timeout=60)
    assert not (tmp_path / "oldest-release").exists()


@pytest.mark.parametrize("rule, said", [
    ({"key": "a", "trigger": "usage.reported", "action": "notify.send"}, "the trigger usage.reported of the saved rules: a."),
    ({"key": "b", "trigger": "spool.low", "action": "hub.send_alert"}, "the action hub.send_alert of the saved rules: b."),
    ({"key": "c", "trigger": "spool.low", "action": "notify.send"}, None),
])
def test_going_back_asks_the_triggers_of_the_saved_rules_too(monkeypatch, rule, said):
    monkeypatch.setattr(config, "load", lambda: {"operational_rules": [rule]})
    why = updates._rules_unfit("0.8.2")
    assert why is None if said is None else said in why
    assert updates._rules_unfit("0.8.90") is None


@pytest.mark.parametrize("target, doing", [("0.8.2", "going back"), ("99.0.0", "updating")])
def test_the_missing_backup_says_what_is_being_done_and_the_command(monkeypatch, target, doing):
    monkeypatch.setattr(update_preflight, "listing", lambda: [])
    monkeypatch.setattr(update_preflight.datastore_mode, "database_authoritative", lambda: False)
    monkeypatch.setattr(update_preflight.datastore_mode, "guard_store", lambda *a: None)
    monkeypatch.setattr(update_preflight, "authority_id", lambda cfg: "g")
    monkeypatch.setattr(update_preflight.moved_store, "in_database", lambda _i: False)
    with pytest.raises(update_preflight.release.ReleaseError) as refused:
        update_preflight.require_backup({"inventory_backend": "native"}, target)
    assert str(refused.value).endswith(f"required before {doing}: sudo spoolwarden backup create")
