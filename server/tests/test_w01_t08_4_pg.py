"""T08-4: a backup brought back into a database an administrator made on a remote PostgreSQL, the way the guide says:
the dba script, `datastore migrate-schema`, pg_restore as a superuser, `datastore rebind --archive`. The server is a
real one that speaks TLS; the stopped services and the root account are stand-ins."""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from sw_epg import TEST_KEY, fill

from spoolwarden import config, datastore_mode as dm, hostlayout, inventory_backends, local_intake_install, output, perms, status
from spoolwarden.backup import policy
from spoolwarden.cli import cmd_datastore, cmd_inventory, context
from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise.secrets_store import encrypt_secret
from spoolwarden.enterprise.store import conninfo, conversion_freeze, datastore_rebind, remote_restore
from spoolwarden.enterprise.store.restore import bound_live, bound_run, pg_dump_restore, target
from spoolwarden.enterprise.store.restore.journal import Refused
from spoolwarden.plugins.print_management import admission_anchor
from test_enterprise_pg_restore_scope import _seed_policy
from test_w01_remote_ca_r2 import PASSWORD, _backup, _database_xml, hub, pki, tls  # noqa: F401 - fixtures
from test_w01_restore_load_pg import _SHAPED, _STATES, _fill_the_rest
from test_w01_t08_2_rules_pg import _AT_BACKUP, _SINCE

pytestmark = [pytest.mark.datastore_record,          # each test binds a record of its own
              pytest.mark.datastore_legacy_split,    # a PostgreSQL file of a Linux Hub
              pytest.mark.skipif(os.name == "nt", reason="a remote database is a Linux Hub's")]

CUTOVER = "c-t084"      # the installation's cutover id
_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "enterprise.md"      # holds the steps of the restore
_FORCED = ("SELECT oid::regclass::text FROM pg_catalog.pg_class WHERE relforcerowsecurity ORDER BY 1")      # held tables
_LEFT = ("SELECT to_regclass('sw_meta.restore_shipped_role'), to_regclass('sw_meta.restore_shipped_grant'), "
         "shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()")      # of a restore


@pytest.fixture
def site(hub, tls, tmp_path, monkeypatch, pg_cluster, capsys):      # noqa: F811 - hub is the imported fixture
    """A bound Hub with a row in every table, its backup, then changed as `_SINCE` says; and the guide's steps."""
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", TEST_KEY)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(perms, "apply", lambda name, fd, *a, **k: os.fchmod(fd, 0o640))
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)
    record_path = tmp_path / "authority" / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record_path)
    monkeypatch.setenv("SPOOLWARDEN_TEST_DATASTORE_RECORD", str(record_path))
    dm.forget_cache()
    dm.ensure_folder()
    old, new = hub.dbname, f"{hub.dbname}_new"
    admin_env = {**os.environ, "PGHOST": re.search(r"host=(\S+)", tls.dsn(old)).group(1), "PGPORT": str(tls.port),
                 "PGUSER": "postgres"}      # the database administrator's own way in

    def su(database=old):
        return psycopg.connect(tls.dsn(database), autocommit=True)

    def run(*statements, database=old):
        with su(database) as conn:
            for statement in statements:
                conn.execute(statement)

    def read(query, database=old):
        with su(database) as conn:
            return conn.execute(query).fetchall()

    for table, column, name in (("policy.config_secret", "value_enc", "ca_bundle"),
                                ("ops.acme_account", "key_enc", "acme_account_key")):
        monkeypatch.setitem(_SHAPED[table], column, encrypt_secret(name, "x"))     # a restore opens every secret
    # the history's names as this release writes them: the Hub's database was built from a template
    run(r"UPDATE ops.schema_migration SET name = regexp_replace(name, '^\d+_(.*)\.sql$', '\1')")
    with su() as conn:
        fill(conn)
        conn.execute("DELETE FROM sw_meta.import_pending")
        conn.execute("DELETE FROM ops.inventory_outbox")
        conn.execute("DELETE FROM delivery.push_subscription")
        conn.execute("DELETE FROM devices.paired_device WHERE device_id = 'dev1'")
        _seed_policy(conn)
        for statement in _AT_BACKUP:
            conn.execute(statement)
        conn.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, 1, 7)",
                     (CUTOVER,))
        failed = _fill_the_rest(conn)      # a reference that leads nowhere is loaded as any row: the triggers are off
        assert {name for name in failed if " -> " not in name} <= {"production.cost_basis_snapshot"}, failed      # needs a real job
        system = str(conn.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0])
    record = dm.transition(None, dm.ENTERPRISE_PG, cutover_id=CUTOVER, system_identifier=system, database_name=old,
                           epoch=7)
    with dm.record_lock():
        dm.write_record(replace(record, generation=1))
    dm.forget_cache()
    archive = _backup(hub, monkeypatch, dump=True)
    run("DELETE FROM inventory.save_intent", *_SINCE)
    password_file = tmp_path / "password"
    password_file.write_text(PASSWORD + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    out = tmp_path / "db-load"

    def psql(*argv):
        subprocess.run([str(Path(pg_cluster.bin_dir) / argv[0]), *argv[1:]], check=True, env=admin_env, cwd=tmp_path,
                       capture_output=True, timeout=120)

    def create(name=new):
        """Step 3: the Hub's dba script under the new name, run by the administrator."""
        capsys.readouterr()
        assert db_cli._cmd_db_dba_script(err_line=print) == 0
        script = tmp_path / "new-database.sql"
        script.write_text(re.sub(rf"\b{old}\b", name, capsys.readouterr().out), encoding="utf-8")
        psql("psql", "-X", "-d", "postgres", "-f", str(script))

    def prepare(database=new, *, to=None, folder=out):
        """Step 4: (exit code, what was printed)."""
        capsys.readouterr()
        code = cmd_datastore._handle_migrate_schema(argparse.Namespace(
            database=database, archive=str(archive), out=str(folder), to=to, password_file=password_file))
        said = capsys.readouterr()
        return code, said.out + said.err

    def load(command):
        """Step 5: the printed command, in the folder, as a superuser."""
        argv = shlex.split(command)
        done = subprocess.run([str(Path(pg_cluster.bin_dir) / argv[0]), *argv[1:]], env=admin_env, cwd=out,
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr

    def rebind(database=new, *, yes=True, disaster=False):
        """Step 6: (exit code, what was printed)."""
        capsys.readouterr()
        code = cmd_datastore._handle_rebind(argparse.Namespace(
            database=database, yes=yes, archive=str(archive), disaster=disaster, password_file=password_file))
        said = capsys.readouterr()
        return code, said.out + said.err

    def loaded():
        """Steps 3 to 5."""
        create()
        code, said = prepare()
        assert code == 0, said
        load(next(line.strip() for line in said.splitlines() if line.strip().startswith("pg_restore ")))

    def binding():
        dm.forget_cache()
        found = dm.read_mode().record
        return (found.mode, found.database_name, found.epoch, conninfo.load_config().dbname)

    yield SimpleNamespace(old=old, new=new, out=out, run=run, read=read, create=create, prepare=prepare, load=load,
                          rebind=rebind, loaded=loaded, binding=binding, dsn=tls.dsn)
    dm.forget_cache()
    for name in (new, f"{old}_full"):
        run(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)", database="postgres")


def _column(site, query: str, database: str) -> list:
    return [row[0] for row in site.read(query, database)]


def test_the_whole_way_of_the_guide(site):
    before = site.binding()
    site.loaded()
    assert site.binding() == before      # nothing is bound before the last step
    assert sorted(path.name for path in site.out.iterdir()) == ["restore.list", "spoolwarden.dump"]
    assert site.out.stat().st_mode & 0o777 == 0o700
    amounts = "SELECT reserved_g, reconciled_g FROM production.material_reservation ORDER BY 1, 2"
    kept = site.read(amounts)
    code, said = site.rebind()
    assert code == 0, said
    mode, database, epoch, configured = site.binding()
    assert (mode, database, configured) == (dm.ENTERPRISE_PG, site.new, site.new)
    assert epoch > before[2]
    assert site.read(amounts, site.new) == kept and kept
    # no wider than the old database was left
    assert _column(site, "SELECT device_id FROM devices.paired_device WHERE device_id IN ('gone', 'station')",
                   site.new) == ["station"]
    assert site.read("SELECT id, active, role_id FROM identity.app_user WHERE id IN ('usr_off', 'usr_down', "
                     "'usr_gone') ORDER BY 1", site.new) == [("usr_down", True, "viewer"),
                                                             ("usr_off", False, "administrator")]
    assert site.read("SELECT count(*) FROM devices.connector_token WHERE token_hash = 'tok'", site.new) == [(0,)]
    assert site.read("SELECT bool_or(enabled) FROM delivery.webhook_rule", site.new) == [(False,)]
    # the database is left as this release has one
    assert _column(site, _FORCED, site.new) == _column(site, _FORCED, site.old)
    assert site.read(_STATES, site.new) == site.read(_STATES, site.old)
    assert site.read(_LEFT, site.new) == [(None, None, None)]
    missing = [name for name in pg_dump_restore.restore_data_tables()
               if site.read(f"SELECT to_regclass('{name}') IS NULL", site.new)[0][0]]
    assert missing == []


def test_migrate_schema_refuses_the_bound_database_and_one_that_holds_anything(site):
    code, said = site.prepare(site.old)
    assert code == 1 and "is the database this Hub is bound to" in said, said
    site.create()
    site.run("CREATE TABLE public.zz_held (id integer)", database=site.new)
    code, said = site.prepare()
    assert code == 1 and "is not empty" in said, said
    assert not site.out.exists()
    assert site.read("SELECT to_regclass('ops.schema_state')", site.new) == [(None,)]


def test_migrate_schema_checks_the_version_and_the_folder(site):
    site.create()
    code, said = site.prepare(to=3)
    assert code == 1 and "not 3" in said, said
    assert not site.out.exists()
    site.out.mkdir()
    code, said = site.prepare()
    assert code == 1 and "does not exist yet" in said, said
    assert "may hold the database unencrypted: remove it" in said, said      # what a stopped run left
    assert site.out.is_dir() and list(site.out.iterdir()) == []
    assert site.read("SELECT to_regclass('ops.schema_state')", site.new) == [(None,)]
    code, said = site.prepare("no such name; --")
    assert code == 1 and "not a database name" in said, said


def test_rebind_refuses_what_was_not_prepared_and_loaded(site):
    before = site.binding()
    site.create()
    code, said = site.rebind()
    assert code == 1 and "was not prepared" in said, said
    code, said = site.prepare()
    assert code == 0, said
    code, said = site.rebind()
    assert code == 1 and "holds no data" in said, said
    site.run("UPDATE ops.schema_state SET version = version - 1", database=site.new)
    code, said = site.rebind()
    assert code == 1 and "schema version is" in said, said
    assert site.binding() == before


def test_a_row_that_differs_from_the_backup_is_refused(site):
    before = site.binding()
    site.loaded()
    site.run("UPDATE devices.paired_device SET name = 'other' WHERE device_id = 'station'", database=site.new)
    code, said = site.rebind()
    assert code == 1 and "devices.paired_device" in said, said
    assert site.binding() == before
    assert site.read(_LEFT, site.new)[0][0] is not None      # nothing of the restore's steps was done


def test_without_the_word_nothing_changes_and_the_command_can_be_given_again(site):
    before = site.binding()
    site.loaded()
    held = _column(site, _FORCED, site.new)      # as the load left it
    code, said = site.rebind(yes=False)
    assert code == 2 and "holds what the backup records" in said, said
    assert site.binding() == before
    assert site.read(_LEFT, site.new)[0][0] is not None
    assert _column(site, _FORCED, site.new) == held and held
    code, said = site.rebind()
    assert code == 0, said


def test_the_question_names_its_word_and_another_answer_changes_nothing(site, monkeypatch):
    before = site.binding()
    site.loaded()
    held = _column(site, _FORCED, site.new)
    asked: list[str] = []      # the prompts the terminal was given
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "y")
    code, said = site.rebind(yes=False)
    assert code == output.CANCELLED and "Nothing changed." in said, said
    assert "Type bind to go on:" in " ".join(f"{said} {' '.join(asked)}".split())
    assert len(asked) == 1
    assert site.binding() == before
    assert _column(site, _FORCED, site.new) == held and held


@pytest.mark.parametrize("cut", ["rules", "bind"])
def test_a_stop_after_the_migration_leaves_the_old_binding_and_a_rerun_ends_it(site, monkeypatch, cut):
    before = site.binding()
    site.loaded()
    module, name = (bound_live, "apply") if cut == "rules" else (datastore_rebind, "bind_above")

    def stop(*_args, **_kwargs):
        raise Refused("test", "stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(module, name, stop)
        code, said = site.rebind()
    assert code == 1 and "stopped here" in said, said
    assert site.binding() == before
    code, said = site.rebind()
    assert code == 0, said
    assert site.binding()[1] == site.new
    assert _column(site, "SELECT device_id FROM devices.paired_device WHERE device_id IN ('gone', 'station')",
                   site.new) == ["station"]


def test_an_old_database_that_is_gone_needs_disaster(site):
    before = site.binding()
    site.loaded()
    site.run(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{site.old}'",
             f"ALTER DATABASE {site.old} RENAME TO {site.old}_full", database="postgres")
    code, said = site.rebind()
    assert code == 1 and "--disaster" in said, said
    assert site.binding() == before
    code, said = site.rebind(disaster=True)
    assert code == 0, said
    assert site.binding()[1] == site.new
    # accounts and devices are as the backup had them
    assert _column(site, "SELECT device_id FROM devices.paired_device WHERE device_id IN ('gone', 'station') "
                         "ORDER BY 1", site.new) == ["gone", "station"]
    site.run(f"ALTER DATABASE {site.old}_full RENAME TO {site.old}", database="postgres")


def test_another_server_another_installation_and_running_services_are_refused(site, monkeypatch):
    site.loaded()
    record = dm.read_mode().record

    def write(**changes):
        dm.forget_cache()
        with dm.record_lock():
            current = dm.read_mode().record
            dm.write_record(replace(current, generation=current.generation + 1, **changes))
        dm.forget_cache()

    write(system_identifier="1234")
    code, said = site.rebind()
    assert code == 1 and "another PostgreSQL server" in said, said
    write(system_identifier=record.system_identifier, cutover_id="other")
    code, said = site.rebind()
    assert code == 1 and "the archive is of another installation" in " ".join(said.split()), said
    write(cutover_id=record.cutover_id)

    def running():
        raise Refused("services", "a unit still runs")

    monkeypatch.setattr(bound_run, "_services_stopped", running)
    code, said = site.rebind()
    assert code == 1 and "a unit still runs" in said, said
    assert site.binding()[1] == site.old


def test_the_options_of_a_loaded_backup_need_the_archive(capsys, monkeypatch):
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_datastore, "_follow_server_ca", lambda: None)
    for extra in ({"disaster": True, "password_file": None}, {"disaster": False, "password_file": "x"}):
        assert cmd_datastore._handle_rebind(argparse.Namespace(database=None, yes=True, archive=None, **extra)) == 2
        assert "go with --archive" in capsys.readouterr().err
    assert cmd_datastore._handle_rebind(argparse.Namespace(
        database=None, yes=True, archive="x.zip", disaster=False, password_file=None)) == 2
    assert "--database" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["Spool_New", "spool$new", "user", "pg_new"])
def test_a_name_the_settings_would_refuse_is_refused_before_anything_is_made(site, name):
    before = site.binding()
    for step in (site.prepare, site.rebind):
        code, said = step(name)
        assert code == 1 and "not a database name" in said, said
    assert not site.out.exists() and site.binding() == before


def _held(site) -> tuple:
    """(admission epoch, admission open, recovery hold) of the loaded database."""
    return site.read("SELECT admission_epoch::text, admission_open, recovery_hold FROM production.control", site.new)[0]


@pytest.mark.parametrize("cut", ["before_the_epoch", "after_the_epoch"])
def test_the_same_command_finishes_a_run_stopped_after_the_bind(site, monkeypatch, cut):
    site.loaded()
    config.paths().etc.chmod(0o750)      # the anchor's folder is not open to the group
    if admission_anchor.read() is None:
        admission_anchor.rotate()      # this Hub admits prints
    at_backup = admission_anchor.read()
    fence = bound_live.fence

    def stop(*args):
        if cut == "after_the_epoch":
            fence(*args)
        raise psycopg.OperationalError("the server went away")

    with monkeypatch.context() as patch:
        patch.setattr(bound_live, "fence", stop)
        code, said = site.rebind()
    assert code == 1 and f"the Hub uses {site.new} now, but the command did not finish" in said, said
    assert "not re-bound" not in said
    bound = site.binding()
    assert bound[1] == bound[3] == site.new
    stopped_with = admission_anchor.read()

    # another database, or the mark of another archive, is still refused
    code, said = site.rebind(site.old)
    assert code == 1 and "was not prepared" in said, said
    mark = site.read("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = "
                     f"'{site.new}'")[0][0]
    site.run(f"COMMENT ON DATABASE {site.new} IS 'spoolwarden remote-restore other'")
    code, said = site.rebind()
    assert code == 1 and "is the database this Hub is bound to" in said, said
    site.run(f"COMMENT ON DATABASE {site.new} IS '{mark}'")
    assert admission_anchor.read() == stopped_with

    code, said = site.rebind()
    assert code == 0 and "it is now finished" in said, said
    assert site.binding() == bound
    now = admission_anchor.read()
    assert now not in (at_backup, stopped_with) and _held(site) == (str(now), False, True)
    code, said = site.rebind()      # nothing is left of that run
    assert code == 1 and "is the database this Hub is bound to" in said, said


def test_a_failure_says_which_database_is_in_use(site, monkeypatch):
    site.loaded()

    def gone(*_args, **_kwargs):
        raise psycopg.OperationalError("the server went away")

    with monkeypatch.context() as patch:
        patch.setattr(bound_live, "apply", gone)
        code, said = site.rebind()
    assert code == 1 and f"not re-bound, the Hub still uses {site.old}" in said, said

    def unwritten(*_args, **_kwargs):
        raise dm.RecordWriteError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(dm, "write_record", unwritten)
        code, said = site.rebind()
    assert code == 1 and f"database.xml names {site.new} now but the record still names {site.old}" in said, said
    code, said = site.rebind()
    assert code == 0, said
    assert site.binding()[1] == site.new


def test_a_damaged_old_database_needs_disaster(site):
    before = site.binding()
    site.loaded()
    site.run("ALTER TABLE devices.paired_device RENAME TO lost")
    code, said = site.rebind()
    assert code == 1 and "cannot be read" in said and "--disaster" in said, said
    assert site.binding() == before
    site.run("ALTER TABLE devices.lost RENAME TO paired_device")


def _remote_section() -> str:
    text = _GUIDE.read_text(encoding="utf-8")
    return text.split("### Restore into a database on a remote PostgreSQL server", 1)[1].split("\n### ", 1)[0]


def test_step_1_of_the_guide_stops_every_unit_step_6_asks_about():
    assert [unit for unit in (*dm.freeze_units(), *conversion_freeze._JOBS, hostlayout.DATASTORE_CHECK_UNIT)
            if not _step_1_stops(unit)] == []


def _step_1_stops(unit: str) -> bool:
    line = next(x.strip() for x in _remote_section().splitlines() if x.strip().startswith("sudo systemctl stop "))
    return any(fnmatch.fnmatch(unit, pattern) for pattern in shlex.split(line)[3:])


def test_step_1_of_the_guide_leaves_the_label_reader_running():
    # nothing starts the reader again before the next start of the machine
    assert [name for name in (local_intake_install.NAME, local_intake_install.LEGACY_NAME)
            if _step_1_stops(f"{name}.service")] == []


def test_the_guide_says_what_is_so():
    section = " ".join(_remote_section().split())
    assert "sudo rm -r /root/db-load" in section and "may hold the database unencrypted" in section
    assert """sed -i "s/:spoolwarden:/:*:/" /""" in section      # the password files stop naming the old database
    assert "without the list" not in section      # such a load is accepted when its rows are the backup's
    assert "every service account is switched off and the SCIM token is removed" in section
    assert "inventory end-save <number>" in section and "inventory changes are still waiting" in section
    assert "run the same command again" in section and "goes on or finishes" in section


def test_a_finishing_run_says_what_the_stopped_one_had_to_say(site, monkeypatch):
    site.loaded()
    lines: list[str] = []      # what the stopped run had to tell the owner

    def keep(real, get):
        def call(*args, **kwargs):
            out = real(*args, **kwargs)
            lines.extend(get(out))
            return out
        return call

    def stop(*_args):
        raise psycopg.OperationalError("the server went away")

    with monkeypatch.context() as patch:
        patch.setattr(bound_live, "apply", keep(bound_live.apply, list))
        patch.setattr(target, "make_inert", keep(target.make_inert, lambda inert: inert.lines()))
        patch.setattr(bound_live, "fence", stop)
        code, said = site.rebind()
    assert code == 1 and lines, said
    code, said = site.rebind()
    assert code == 0 and "it is now finished" in said, said
    assert [line for line in lines if line not in said] == []
    assert not (dm.record_path().parent / remote_restore.NOTES).exists()


def test_a_failure_before_the_bind_does_not_claim_it_for_the_same_name(site, monkeypatch):
    """A database on another server can have the old one's name: here the record holds the old server's."""
    site.loaded()
    dm.forget_cache()
    with dm.record_lock():
        current = dm.read_mode().record
        dm.write_record(replace(current, generation=current.generation + 1, database_name=site.new,
                                system_identifier="1234"))
    dm.forget_cache()

    def gone(*_args):
        raise psycopg.OperationalError("the server went away")

    monkeypatch.setattr(remote_restore, "_owner", gone)
    code, said = site.rebind()
    assert code == 1 and "Hub uses" not in said, said
    assert (f"not re-bound, the Hub is still bound to {site.new} of the PostgreSQL server with cluster identifier "
            "1234") in " ".join(said.split()), said


def test_the_steps_about_unfinished_saves_work_in_the_order_of_the_guide(site, monkeypatch, tmp_path, capsys):
    site.loaded()
    # a save that was left after the backup, in the database the Hub is still bound to
    columns = [row[0] for row in site.read("SELECT column_name FROM information_schema.columns WHERE table_schema = "
                                           "'inventory' AND table_name = 'save_intent' AND is_generated = 'NEVER' "
                                           "ORDER BY ordinal_position", site.new)]
    listed = ", ".join(columns)
    with psycopg.connect(site.dsn(site.new)) as source, psycopg.connect(site.dsn(site.old)) as sink:
        rows = source.execute(f"SELECT {listed} FROM inventory.save_intent WHERE link_state = 'pending'").fetchall()
        assert rows
        with sink.cursor() as cur:
            cur.executemany(f"INSERT INTO inventory.save_intent ({listed}) VALUES "
                            f"({', '.join(['%s'] * len(columns))})", rows)
    site.run(f"UPDATE inventory.save_intent SET installation = '{CUTOVER}', created_at = now() - interval '1 hour'")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    kind = inventory_backends.configured_client.__kwdefaults__["default"]      # the class of the inventory client

    def client(*_args, **_kwargs):
        found = kind(f"http://127.0.0.1:{port}")
        found.inventory_backend_key = "native"
        return found

    monkeypatch.setattr(inventory_backends, "configured_client", client)
    monkeypatch.setattr(context, "_require_root", lambda *a, **k: True)
    running: list[subprocess.Popen] = []      # the inventory service, while the guide has it started

    def start():
        code = ("import os, pathlib; from spoolwarden import datastore_mode as dm; "
                "dm.record_path = lambda: pathlib.Path(os.environ['SPOOLWARDEN_TEST_DATASTORE_RECORD']); "
                "from spoolwarden import native_inventory_service as s; "
                f"import sys; sys.argv = ['svc', sys.argv[1], '--port', '{port}']; s.main()")
        running.append(subprocess.Popen([sys.executable, "-c", code, str(policy.native_db())], stdin=subprocess.DEVNULL))
        for _ in range(120):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=2).close()
                return
            except OSError:
                time.sleep(0.5)
        raise AssertionError("the inventory service did not start")

    def stop():
        while running:
            service = running.pop()
            service.terminate()
            service.wait(60)

    def services_stopped():
        if running:
            raise Refused("services", "a unit still runs")

    monkeypatch.setattr(bound_run, "_services_stopped", services_stopped)
    code, refusal = site.rebind()
    assert code == 1 and "saves have not finished" in refusal, refusal
    row = next(x for x in _remote_section().splitlines() if x.startswith("| Weigh Station saves"))
    steps = [command for command in re.findall(r"`([^`]+)`", row) if command.startswith("sudo ")]
    unit = hostlayout.INVENTORY_UNIT
    assert steps == [f"sudo systemctl start {unit}", "sudo spoolwarden status",
                     "sudo spoolwarden inventory end-save <number>", f"sudo systemctl stop {unit}"]
    said = " ".join(refusal.split())      # the refusal gives the same commands in the same order
    assert sorted(steps, key=said.index) == steps
    numbers: list[str] = []      # of the saves, as `status` shows them
    try:
        start()
        for found in status.station_save_rows():
            numbers += re.findall(r"inventory end-save (\w+)", found.fix)
        assert len(numbers) == len(rows)
        for number in numbers:
            capsys.readouterr()
            assert cmd_inventory.cmd_end_save(number) == 0, capsys.readouterr()
    finally:
        stop()
    code, said = site.rebind()
    assert code == 0, said
