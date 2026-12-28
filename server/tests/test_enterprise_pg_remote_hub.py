"""A Hub on a database of another machine, through every way docs/enterprise.md §4 describes (F108): TLS with a client
certificate or a SCRAM password, the default role names or names of one's own. A second PostgreSQL cluster stands for
the organisation's server; it is set up with the DBA script the program prints and the pg_hba line at its end."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest
import sw_leftovers

from spoolwarden import config, datastore_mode as dm
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import cluster, conninfo, remote, server_ca
from test_enterprise_pg_remote import _CUSTOM_ROLES, _extract_hostssl_line, _free_tcp_port, _generate_tls_pki
from test_w01_t06_3 import Units, hub  # noqa: F401 - hub is a fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the Hub runs on Linux")    # systemd, peer roles
if sys.platform != "win32":
    import pwd

SERVER_DNS = "pg.remote.test"  # the name in the server's certificate; the address is pinned with hostaddr
NAMES = {"default": {key: f"sw_{key}" for key in _CUSTOM_ROLES}, "own": dict(_CUSTOM_ROLES)}  # the two sets of roles
# every way of section 4, with both sets of names
WAYS = [pytest.param((auth, names), id=f"{auth}-{names}") for auth in ("cert", "scram-sha-256") for names in NAMES]
# the processes that open a store; nothing opens one as "owner", which the migrations and the move connect as directly
PROCESSES = {name: keys for name, keys in conninfo.PROCESS_ROLE_MAP.items() if name != "owner"}
SUFFIXES = {"cert": ("crt", "key"), "scram-sha-256": ("pass",)}  # a login role's credential files, by way


def _start_server(pg_cluster, tmp_path: Path, request, auth: str, roles: dict[str, str]) -> SimpleNamespace:
    """The organisation's server and what its DBA hands to the Hub: database.xml, the CA and the credential files."""
    bin_dir = Path(pg_cluster.bin_dir)
    data_dir = tmp_path / "pg-remote"
    # short and beside tmp_path: <sock_dir>/.s.PGSQL.<port> must stay under the 108-byte Unix socket path limit
    sock_dir = sw_leftovers.own(tempfile.mkdtemp(prefix="fkrem-"))
    request.addfinalizer(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
    port = _free_tcp_port()
    logins = [roles[key] for key in remote.LOGIN_ROLE_KEYS]
    pki = _generate_tls_pki(tmp_path / "pki", SERVER_DNS, logins)
    cfg = {"mode": "remote", "host": SERVER_DNS, "hostaddr": "127.0.0.1", "port": port, "dbname": "spoolwarden_hub",
           "sslmode": "verify-full", "sslrootcert": str(pki["ca"]), "auth": auth, "min_tls": "TLSv1.3",
           "client_cidr": "127.0.0.1/32", "roles": dict(roles)}
    dba_sql = remote.render_dba_script(cfg)

    subprocess.run([str(bin_dir / "initdb"), "-D", str(data_dir), "-U", "postgres", "--auth=trust", "--no-sync",
                    "-E", "UTF8", "--locale=C"], check=True, capture_output=True, timeout=60)
    with (data_dir / "postgresql.conf").open("a", encoding="utf-8") as fh:
        fh.write(f"\nlisten_addresses = '127.0.0.1'\nport = {port}\nunix_socket_directories = '{sock_dir}'\n"
                 "password_encryption = 'scram-sha-256'\nssl = on\n"
                 f"ssl_ca_file = '{pki['ca']}'\nssl_cert_file = '{pki['server_crt']}'\n"
                 f"ssl_key_file = '{pki['server_key']}'\nssl_min_protocol_version = 'TLSv1.3'\n"
                 "fsync = off\ntimezone = 'UTC'\n")
    (data_dir / "pg_hba.conf").write_text(f"local all postgres trust\n{_extract_hostssl_line(dba_sql)}\n",
                                          encoding="utf-8")
    control = [str(bin_dir / "pg_ctl"), "-D", str(data_dir)]
    for attempt in range(3):    # another worker may take the free port before this server binds it
        done = subprocess.run([*control, "-l", str(tmp_path / "pg-remote.log"), "-w", "-t", "60", "start"],
                              check=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=75)
        if not done.returncode:
            break
        assert attempt < 2, (tmp_path / "pg-remote.log").read_text(encoding="utf-8")[-2000:]
        port = cfg["port"] = _free_tcp_port()
        with (data_dir / "postgresql.conf").open("a", encoding="utf-8") as fh:
            fh.write(f"port = {port}\n")    # the last setting wins
    request.addfinalizer(lambda: subprocess.run([*control, "-m", "immediate", "stop"], capture_output=True,
                                                check=False, timeout=60))

    def psql(sql: str, dbname: str = "postgres") -> str:
        done = subprocess.run([str(bin_dir / "psql"), "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-h", str(sock_dir),
                               "-p", str(port), "-U", "postgres", "-d", dbname], input=sql, capture_output=True,
                              text=True, timeout=60, check=False)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    psql(dba_sql)
    return SimpleNamespace(cfg=cfg, pki=pki, port=port, psql=psql, roles=roles, auth=auth, socket=str(sock_dir))


def _write_hub_files(server: SimpleNamespace, etc: Path) -> None:
    """database.xml and the root credential files, as §4 has the owner put them."""
    creds = etc / "enterprise" / "db"
    creds.mkdir(parents=True, exist_ok=True)
    for key in remote.LOGIN_ROLE_KEYS:
        role = server.roles[key]
        if server.auth == "cert":
            shutil.copyfile(server.pki[f"{role}_crt"], creds / f"{key}.crt")
            shutil.copyfile(server.pki[f"{role}_key"], creds / f"{key}.key")
        else:
            password = f"test-only-{role}"
            server.psql(f"ALTER ROLE {role} PASSWORD '{password}';")
            (creds / f"{key}.pass").write_text(f"{SERVER_DNS}:{server.port}:spoolwarden_hub:{role}:{password}\n",
                                               encoding="utf-8")
        for suffix in SUFFIXES[server.auth]:
            os.chmod(creds / f"{key}.{suffix}", 0o600)
    shutil.copyfile(server.pki["ca"], creds / "ca.pem")
    cfg = server.cfg
    names = " ".join(f'{key}="{name}"' for key, name in server.roles.items())
    (etc / "enterprise" / "database.xml").write_text(
        '<enterprise-database version="1">\n'
        f'  <server mode="remote" host="{cfg["host"]}" hostaddr="{cfg["hostaddr"]}" port="{cfg["port"]}" '
        f'dbname="spoolwarden_hub" sslmode="verify-full" sslrootcert="{creds / "ca.pem"}" auth="{server.auth}" '
        f'min_tls="TLSv1.3" client_cidr="127.0.0.1/32"/>\n  <roles {names}/>\n</enterprise-database>\n',
        encoding="utf-8")


@pytest.fixture(params=WAYS)
def switched_on(request, pg_cluster, tmp_path, hub, monkeypatch):  # noqa: F811 - hub is the fixture
    """A Hub whose Enterprise module was switched on against the server, as `modules apply` does it."""
    auth, names = request.param
    store.reset_for_tests()
    server = _start_server(pg_cluster, tmp_path, request, auth, NAMES[names])
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    _write_hub_files(server, hub.etc)
    db_cfg = cluster.read_database_config()
    server_ca.sync(str(db_cfg["sslrootcert"]))
    cluster.migrate_and_import_events(db_cfg=dict(db_cfg), end_sessions=True)
    server.hub = hub
    yield server
    store.reset_for_tests()     # a pool left to a stopped server would answer the next test in this worker


def _store_health(process: str) -> dict:
    from spoolwarden.enterprise.store import get as get_store
    pooled = get_store(process)
    try:
        return pooled.health()
    finally:
        pooled.close()


def test_every_process_connects_with_its_own_roles(switched_on):
    for process, keys in PROCESSES.items():
        health = _store_health(process)
        assert health.get("connected"), (process, keys, health)


def test_status_as_root_reads_the_database_the_units_use(switched_on, monkeypatch):
    from spoolwarden import database_ask, moved_store
    from spoolwarden.enterprise.store.health import summary
    monkeypatch.setattr(moved_store, "_NAMED", "helper")    # what `spoolwarden status` is as root
    with database_ask.once():
        database_ask.ask()
        row = summary.status_row()
        database_ask.check()     # no read after the question is refused
    assert "unreachable" not in row["text"], row


def test_the_move_to_postgresql(switched_on, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import activation_archive, conversion_preflight, conversion_recovery
    from spoolwarden.enterprise.store import conversion_freeze as freezer
    from spoolwarden.import_adapters import core
    from sw_sources import _seed
    units = Units()
    monkeypatch.setattr(activation_archive, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: switched_on.hub))
    _seed(switched_on.hub.inventory / "inventory.db", switched_on.hub.inventory / "inventory-meta.db")
    config.save({**config.load(), "inventory_backend": conversion_preflight.NATIVE}, from_helper=True)
    monkeypatch.setattr(freezer, "WORK", tmp_path / "work")
    monkeypatch.setattr(conversion_preflight, "newest_backup",    # the archive is backup's own, not under test
                        lambda: conversion_preflight.Backup(time.time() - 60, True, conversion_preflight.NATIVE))
    facts_remote, database, note = conversion_preflight._database_facts()
    assert (facts_remote, note) == (True, ""), note
    assert not database.missing_roles and not database.missing_tables, database
    conversion_recovery.start(switched_on.hub, accept=lambda report: True, activate=activation_archive.activate,
                              work=tmp_path / "work", run=units.run, is_active=units.active,
                              proc_root=tmp_path / "none", dump=lambda path, *, holder: path.write_bytes(b"dump"))
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    for process in PROCESSES:
        assert _store_health(process).get("connected"), process


def test_a_backup_dump_is_taken_with_the_backup_role(switched_on, tmp_path):
    from spoolwarden.enterprise.store import restore
    manifest = restore.dump_to_file(tmp_path / "snap.dump")
    assert (tmp_path / "snap.dump").stat().st_size > 0 and manifest.schema_version > 0


def test_a_restore_drill_passes(switched_on):
    from spoolwarden.enterprise.store import drill
    result = drill.run_drill()
    assert result.ok, result.reason


# what a unit runs: its own configuration and credentials, one connection per login role it is handed
UNIT_CONNECT = """
import psycopg
from spoolwarden.enterprise.store import conninfo
cfg = conninfo.require_config(process="service")
for key in ("service_r", "service_w"):
    with psycopg.connect(conninfo.build_conninfo(cfg, key)) as conn:
        print("role", conn.execute("SELECT current_user::text").fetchone()[0])
"""


def test_a_unit_of_the_service_account_connects_with_the_credentials_systemd_hands_it(switched_on):
    """A real transient unit: not root, its credentials from LoadCredential=, as the Hub's drop-ins write them."""
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    if shutil.which("systemd-run") is None or subprocess.run([*sudo, "true"], capture_output=True, check=False).returncode:
        pytest.skip("needs systemd-run as root")
    creds = switched_on.hub.etc / "enterprise" / "db"
    loads = [f"-pLoadCredential=db_{way}.{suffix}:{creds / f'service_{way}.{suffix}'}"
             for way in ("r", "w") for suffix in SUFFIXES[switched_on.auth]]
    env = [f"--setenv={name}={value}" for name, value in os.environ.items()
           # LD_LIBRARY_PATH: where an interpreter like setup-python's finds its own libpython
           if name.startswith(("FK_", "SPOOLWARDEN_")) or name in ("PYTHONPATH", "LD_LIBRARY_PATH")]
    done = subprocess.run([*sudo, "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                           f"--unit=swt-rpg-{uuid.uuid4().hex}", f"-pUser={pwd.getpwuid(os.getuid()).pw_name}",
                           f"-pWorkingDirectory={os.getcwd()}", *loads, *env, sys.executable, "-c", UNIT_CONNECT],
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["role", switched_on.roles["service_r"], "role", switched_on.roles["service_w"]]
    assert "password file" not in done.stderr, done.stderr


def test_a_refused_rights_check_names_the_role_and_the_right(switched_on):
    from spoolwarden.enterprise import db_cli
    service = switched_on.roles["service_w"]    # given a right it must not have
    switched_on.psql(f"ALTER ROLE {service} BYPASSRLS;")
    said: list[str] = []    # what the command says on stderr
    rc = db_cli._cmd_db_migrate(SimpleNamespace(), err_line=said.append, audit_fn=lambda *args: None)
    assert rc == 1
    assert f"role {service} has forbidden privilege(s): BYPASSRLS" in said[-1] and "NOBYPASSRLS" in said[-1], said
    assert "restore" not in said[-1] and "unavailable" not in said[-1], said


def test_an_audit_check_refused_for_a_right_too_many_says_what_to_take_away(switched_on):
    from spoolwarden.enterprise import db_cli
    for role in switched_on.roles.values():    # whichever role the command logs in with
        switched_on.psql(f"ALTER ROLE {role} CREATEROLE;")
    said: list[str] = []    # what the command says on stderr
    rc = db_cli._cmd_audit_verify(SimpleNamespace(), err_line=said.append)
    assert rc == 1
    assert "has forbidden privilege(s): CREATEROLE" in said[-1] and "NOCREATEROLE" in said[-1], said
    assert any(role in said[-1] for role in switched_on.roles.values()), said


@pytest.mark.parametrize(("key", "right", "words"), [
    ("helper_w", "BYPASSRLS", "has forbidden privilege(s): BYPASSRLS"),
    ("owner", "NOLOGIN", "is not permitted to log in")])
def test_the_status_row_tells_a_refused_role_it_does_not_log_in_with(switched_on, key, right, words):
    from spoolwarden.enterprise.store import health
    role = switched_on.roles[key]
    switched_on.psql(f"ALTER ROLE {role} {right};")
    health._reset_health_state_for_tests()
    row = health.status_row()
    assert row["state"] == "fail" and f"role {role} {words}" in row["text"], row
    assert "unavailable" not in row["text"] and "modules apply" not in row["fix"], row


@pytest.mark.parametrize(("right", "words"), [("CREATEROLE", "has forbidden privilege(s): CREATEROLE"),
                                              ("NOLOGIN", "is not permitted to log in")])
def test_a_migrate_refused_for_the_owners_rights_names_them_alone(switched_on, right, words):
    from spoolwarden.enterprise import db_cli
    owner = switched_on.roles["owner"]    # the role the migrate logs in with
    switched_on.psql(f"ALTER ROLE {owner} {right};")
    said: list[str] = []    # what the command says on stderr
    assert db_cli._cmd_db_migrate(SimpleNamespace(), err_line=said.append, audit_fn=lambda *args: None) == 1
    assert f"role {owner} {words}" in said[-1] and "RLS gate failed" not in said[-1], said


def test_the_owner_counts_as_a_helper_writer_under_its_own_name(switched_on):
    from spoolwarden.enterprise.store import repos
    conn = psycopg.connect(dbname="spoolwarden_hub", host=switched_on.socket, port=switched_on.port, user="postgres")
    with conn, conn.cursor() as cur:
        cur.execute(f"SET SESSION AUTHORIZATION {switched_on.roles['owner']}")
        assert repos._is_helper_writer(SimpleNamespace(cur=cur))


def test_a_role_named_without_the_configuration_is_the_one_database_xml_names(switched_on):
    from spoolwarden.enterprise.store.restore import models
    for key in ("owner", "backup"):
        assert models._default_role_name(key) == switched_on.roles[key]


def test_a_command_says_the_database_is_away_only_when_it_is(capsys):
    from spoolwarden.cli import enterprise_ops
    from spoolwarden.enterprise import db_cli
    from spoolwarden.enterprise.store import errors
    answered = [errors.RoleCheckError("role x owns database objects", check="owns_nothing"),
                errors.SchemaIncompatibleError("schema 3 is older than 5"), errors.StoreBusy(), errors.CommitUnknown()]
    for exc in answered:    # the database answered each of these
        said = db_cli.unavailable_message(exc)
        assert said != db_cli.DB_UNAVAILABLE_MSG and "restore" not in said, (exc, said)
    for exc in (errors.StoreUnavailable("timeout expired"), errors.Unreachable("no answer")):
        assert db_cli.unavailable_message(exc) == db_cli.DB_UNAVAILABLE_MSG
    assert "restore it first" not in db_cli.DB_UNAVAILABLE_MSG
    assert enterprise_ops._enterprise_db_unavailable(answered[0]) == 1
    assert "REASSIGN OWNED BY" in capsys.readouterr().err


def test_an_event_that_waited_is_released_under_the_backup_role_of_this_hub(monkeypatch):
    from spoolwarden.enterprise.store import activation, event_import
    granted: list[str] = []    # the roles a month partition was made readable for
    monkeypatch.setattr(activation, "_decode", lambda value: {"stored_at": datetime(2026, 1, 2, tzinfo=timezone.utc)})
    monkeypatch.setattr(event_import, "_ensure_event_month_partition", lambda cur, when, role: granted.append(role))
    cur = MagicMock()
    waiting = cur.connection.cursor.return_value.__enter__.return_value    # the cursor the server holds
    waiting.__iter__.return_value = [("audit.event", "{}")]                # the waiting row
    cur.fetchall.return_value = []                                         # the table's json columns
    cur.fetchone.side_effect = [("corp_backup",), (None,)]      # ops.process_role for "backup", no removal record
    activation._release_waiting(cur, "run")
    assert granted == ["corp_backup"]


def test_a_removal_recorded_at_the_release_is_under_the_backup_role_of_this_hub(monkeypatch):
    from spoolwarden.enterprise.store import activation, event_import
    appended: list[str] = []    # the roles a removal record was appended under
    monkeypatch.setattr(event_import, "append_pruned", lambda cur, values, months, role: appended.append(role))
    cur = MagicMock()
    cur.fetchall.return_value = []                                              # nothing waited
    cur.fetchone.side_effect = [([{"partition": "events-files"}],), ("corp_backup",)]   # the removal, then the role
    activation._release_waiting(cur, "run")
    assert appended == ["corp_backup"]


def _cut(server: SimpleNamespace, role: str) -> None:
    """End the role's connections, so a pool has to make new ones."""
    server.psql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '{role}';")


def _use(pooled) -> Exception | None:
    """What a request on the running Hub's pool is told."""
    try:
        with pooled._read_connector.connection() as conn:
            conn.execute("SELECT 1")
    except store.StoreUnavailable as exc:
        return exc
    return None


def test_a_running_hub_tells_a_wrong_right_at_both_sign_ins(switched_on):
    from spoolwarden.api import middleware
    from spoolwarden.enterprise.store.errors import RIGHTS_REASON
    from spoolwarden.setup_page import auth_gate
    role = switched_on.roles["service_r"]
    pooled = store.get("service")
    try:
        assert _use(pooled) is None
        switched_on.psql(f"ALTER ROLE {role} SUPERUSER;")
        _cut(switched_on, role)
        said = _use(pooled)
        assert f"role {role} has forbidden privilege(s): SUPERUSER" in str(said), said
        assert json.loads(middleware._db_unavailable_response(said).body)["reason"] == RIGHTS_REASON
        assert "rights" in auth_gate.db_unavailable_body(said)["message"]
        switched_on.psql(f"ALTER ROLE {role} NOSUPERUSER;")
        deadline = time.monotonic() + 30    # the pool tries again in its own time
        while _use(pooled) is not None:
            assert time.monotonic() < deadline
        # it has worked again: the old refusal is not told when the server refuses for another reason
        switched_on.psql("ALTER DATABASE spoolwarden_hub ALLOW_CONNECTIONS false;")
        _cut(switched_on, role)
        later = _use(pooled)
        assert later is not None and "SUPERUSER" not in str(later), later
    finally:
        pooled.close()


def test_a_service_role_that_owns_an_object_is_in_the_status_row(switched_on, monkeypatch):
    from spoolwarden.enterprise.store import health
    from spoolwarden.enterprise.store.health import probes
    monkeypatch.setattr(probes, "_default_process", lambda: "helper")     # as `db status` run by root: no service_w pool
    role = switched_on.roles["service_w"]
    switched_on.psql(f"CREATE SCHEMA sw_test; CREATE TABLE sw_test.owned (); ALTER TABLE sw_test.owned OWNER TO {role};",
                     "spoolwarden_hub")
    health._reset_health_state_for_tests()
    row = health.status_row()
    assert row["state"] == "fail" and f"runtime role {role} owns database objects" in row["text"], row
    assert "REASSIGN OWNED" in row["fix"], row


@pytest.mark.parametrize("key", ["helper_r", "service_r"])
def test_a_role_that_may_not_connect_is_named_with_the_grant(switched_on, key):
    from spoolwarden.enterprise.store import health
    role = switched_on.roles[key]
    switched_on.psql(f"REVOKE CONNECT ON DATABASE spoolwarden_hub FROM {role};")
    health._reset_health_state_for_tests()
    row = health.status_row()
    assert row["state"] == "fail" and f"role {role} may not connect to database spoolwarden_hub" in row["text"], row
    assert "GRANT CONNECT ON DATABASE" in row["fix"], row


def test_a_running_hub_tells_a_withdrawn_connect(switched_on):
    role = switched_on.roles["service_r"]
    pooled = store.get("service")
    try:
        assert _use(pooled) is None
        switched_on.psql(f"REVOKE CONNECT ON DATABASE spoolwarden_hub FROM {role};")
        _cut(switched_on, role)
        said = _use(pooled)
        assert f"role {role} may not connect to database spoolwarden_hub" in str(said), said
    finally:
        pooled.close()
