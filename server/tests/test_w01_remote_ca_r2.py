"""D700, F73 second round: the copy of a remote server's CA survives a restore, is made before rebind and the boot
check connect, holds only certificates written anew, and fails as a FAIL line."""
from __future__ import annotations

import argparse
import errno
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import enterprise_seal
import pytest
import sw_leftovers

from fakes import serving
from spoolwarden import apply, backup, config, datastore_mode as dm
from spoolwarden.apply import executor
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import store as enterprise_store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import cluster, conninfo, remote, render, server_ca
from spoolwarden.enterprise.store.errors import RoleCheckError
from spoolwarden.enterprise.store.health import probes, summary
from test_backup import native_inventory
from test_enterprise_pg_remote import _generate_tls_pki

pytestmark = [pytest.mark.datastore_legacy_split,    # a PostgreSQL file of a Linux Hub
              pytest.mark.skipif(os.name == "nt", reason="a remote database is a Linux Hub's")]

ADDRESS = "127.0.0.2"                    # where the database server listens
HOST = "pg.remote.test"                  # the name its certificate carries
PASSWORD = "a-long-backup-password"      # the backups' password
KEY = b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"    # any private key block
_names = iter(range(1, 1000))            # one database name per test


@pytest.fixture(scope="module")
def pki():
    """Two issuers: the server's CA and another one."""
    base = sw_leftovers.own(tempfile.mkdtemp(prefix="rc2-pki-"))
    yield SimpleNamespace(server=_generate_tls_pki(base / "one", HOST, []),
                          other=_generate_tls_pki(base / "two", HOST, []))
    shutil.rmtree(base)


@pytest.fixture(scope="module")
def tls(pki, pg_cluster):
    """A real PostgreSQL that speaks TLS, with the product's roles and schema in the database `sw`."""
    import psycopg

    base = sw_leftovers.own(tempfile.mkdtemp(prefix="rc2-pg-"))
    data, port, bin_dir = base / "data", serving.free_port(), Path(pg_cluster.bin_dir)
    started = False

    def run(*argv):
        subprocess.run([str(bin_dir / argv[0]), *argv[1:]], check=True, capture_output=True, timeout=120)

    def dsn(dbname, user="postgres"):
        return f"host={base} port={port} dbname={dbname} user={user}"

    try:
        run("initdb", "-D", str(data), "-U", "postgres", "--auth=trust", "--no-sync", "-E", "UTF8", "--locale=C")
        with (data / "postgresql.conf").open("a") as fh:
            fh.write(f"\nlisten_addresses = '{ADDRESS}'\nport = {port}\nunix_socket_directories = '{base}'\n"
                     f"ssl = on\nssl_cert_file = '{pki.server['server_crt']}'\nfsync = off\n"
                     f"ssl_key_file = '{pki.server['server_key']}'\nssl_min_protocol_version = 'TLSv1.3'\n"
                     "max_locks_per_transaction = 256\n")
        (data / "pg_hba.conf").write_text("local all all trust\nhostssl all all 127.0.0.0/8 trust\n")
        subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-l", str(base / "log"), "-w", "start"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=75)
        started = True
        sql = Path(enterprise_store.__file__).with_name("bootstrap.sql")
        run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", str(base), "-p", str(port), "-U", "postgres", "-d",
            "postgres", "-f", str(sql))
        with psycopg.connect(dsn("postgres"), autocommit=True) as conn:
            conn.execute("CREATE DATABASE sw OWNER sw_owner ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' "
                         "TEMPLATE template0")
            conn.execute("GRANT CONNECT ON DATABASE sw TO sw_backup, sw_service_r, sw_service_w, sw_web_r, "
                         "sw_helper_r, sw_helper_w, sw_inventory_r, sw_inventory_w")
        with psycopg.connect(dsn("sw"), autocommit=True) as conn:
            conn.execute("\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)))
        with psycopg.connect(dsn("sw", "sw_owner")) as conn:
            render.build_template_db(conn)
        yield SimpleNamespace(port=port, dsn=dsn)
    finally:
        if started:
            subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "stop"],
                           capture_output=True, timeout=75)
        shutil.rmtree(base, ignore_errors=True)


def _database_xml(port: int, dbname: str, source: Path) -> None:
    etc = config.paths().etc
    (etc / "enterprise").mkdir(parents=True, exist_ok=True)
    creds = etc / "enterprise" / "db"    # no client certificate: the server asks for none
    creds.mkdir(parents=True, exist_ok=True)
    roles = " ".join(f'{key}="{role}"' for key, role in conninfo.DEFAULT_ROLES.items())
    (etc / "enterprise" / "database.xml").write_text(
        f'<enterprise-database version="1"><server mode="remote" host="{HOST}" hostaddr="{ADDRESS}" '
        f'port="{port}" dbname="{dbname}" sslmode="verify-full" sslrootcert="{source}" auth="cert" '
        f'min_tls="TLSv1.3" credentials_dir="{creds}"/><roles {roles}/></enterprise-database>')


@pytest.fixture
def hub(tmp_path, monkeypatch, tls, pki):
    """A Hub with its database on the TLS server, the CA file at the documented place and the copy made."""
    import psycopg

    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("SPOOLWARDEN_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    dbname = f"rc2_{next(_names)}"
    with psycopg.connect(tls.dsn("postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {dbname} OWNER sw_owner TEMPLATE sw")
        conn.execute(f"GRANT CONNECT ON DATABASE {dbname} TO sw_backup, sw_service_r, sw_service_w, sw_web_r, "
                     "sw_helper_r, sw_helper_w, sw_inventory_r, sw_inventory_w")
    with psycopg.connect(tls.dsn(dbname), autocommit=True) as conn:
        conn.execute("\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)))
    source = tmp_path / "etc" / "enterprise" / "db" / "ca.pem"
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pki.server["ca"], source)
    _database_xml(tls.port, dbname, source)
    enterprise_store.reset_for_tests()
    server_ca.sync(str(source))
    yield SimpleNamespace(path=tmp_path, source=source, dbname=dbname, dsn=lambda: tls.dsn(dbname))
    enterprise_store.reset_for_tests()
    with psycopg.connect(tls.dsn("postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE)")


def _revocations(hub) -> int:
    import psycopg

    with psycopg.connect(hub.dsn()) as conn:
        return conn.execute("SELECT count(*) FROM auth.session_revocation").fetchone()[0]


def _backup(hub, monkeypatch, *, dump: bool) -> Path:
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    backup.write_password(PASSWORD)
    (hub.path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    native_inventory(hub.path, monkeypatch)
    if not dump:
        monkeypatch.setattr(backup.archive, "_enterprise_dump", lambda *a: None)
    return backup.create()


@pytest.mark.parametrize("dump,apply_status", [(True, 0), (True, 1), (False, 0), (False, 1)])
def test_a_restore_keeps_the_copy_and_ends_the_sign_ins(hub, monkeypatch, dump, apply_status):
    saved = _backup(hub, monkeypatch, dump=dump)
    before = _revocations(hub)
    said: list[str] = []
    at_apply: list[str | None] = []      # the copy's state when the apply command runs

    def run(command):
        at_apply.append(server_ca.problem())
        return apply_status

    backup.restore(saved, yes=True, run=run, out=said.append)
    assert at_apply and set(at_apply) == {None}, said
    assert server_ca.problem() is None
    assert _revocations(hub) > (0 if dump else before), said
    assert not any("revoke-all-sessions" in line for line in said), said


def test_a_revocation_that_fails_is_told_in_one_line(hub, monkeypatch):
    from spoolwarden.enterprise import sessions

    saved = _backup(hub, monkeypatch, dump=False)

    def fail(**_kw):
        raise ValueError("no")

    monkeypatch.setattr(sessions, "revoke_all_sessions", fail)
    monkeypatch.setattr(sessions, "clear_seals", fail)
    said: list[str] = []
    backup.restore(saved, yes=True, run=lambda command: 0, out=said.append)
    told = [line for line in said if "revoke-all-sessions" in line]
    assert len(told) == 1 and "(ValueError)" in told[0] and "\n" not in told[0], said


def _stale_record(hub, tmp_path, monkeypatch) -> None:
    """A record of this test's own that says the database is an older copy than the one last used."""
    import psycopg

    path = tmp_path / "authority" / dm.RECORD_NAME
    path.parent.mkdir()
    monkeypatch.setattr(dm, "record_path", lambda: path)
    with psycopg.connect(hub.dsn()) as conn:    # a Hub bound to this database: its one cutover row
        conn.execute("INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) VALUES ('c-1', 1, 7)")
        system = conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()[0]
    with dm.record_lock():
        dm.forget_cache()
        bound = dm.transition(None, dm.ENTERPRISE_PG, cutover_id="c-1", system_identifier=system,
                              database_name=hub.dbname, epoch=9)
        dm.write_record(replace(bound, generation=1))
        dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="stale_dataset"))
    dm.forget_cache()


@pytest.mark.datastore_record    # it writes a record of its own
@pytest.mark.parametrize("copy", ["of the old CA", "missing"])
def test_rebind_takes_a_changed_ca_over_first(hub, pki, tmp_path, monkeypatch, capsys, copy):
    _stale_record(hub, tmp_path, monkeypatch)
    server_ca.path().write_bytes(server_ca.certificates(Path(pki.other["ca"]).read_bytes()))
    if copy == "missing":
        server_ca.path().unlink()
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    status = cmd_datastore._handle_rebind(argparse.Namespace(database=None, yes=True))
    said = capsys.readouterr()
    assert status == 0, said.out + said.err
    assert dm.read_mode().mode == dm.ENTERPRISE_PG


def test_the_boot_check_makes_a_missing_copy(hub, monkeypatch):
    server_ca.path().unlink()
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    assert cmd_datastore._handle_check_start(argparse.Namespace()) == 0
    assert server_ca.problem() is None


def test_only_certificates_are_taken_and_written_anew(pki, tmp_path):
    import base64
    import ssl

    one, two = (server_ca.certificates(Path(p["ca"]).read_bytes()) for p in (pki.server, pki.other))
    begin, end = b"-----BEGIN CERTIFICATE-----\n", b"-----END CERTIFICATE-----\n"
    crl = b"-----BEGIN X509 CRL-----\nAAAA\n-----END X509 CRL-----\n"
    comment = b"# copy from -----BEGIN CERTIFICATE----- to the end\n"
    assert server_ca.certificates(comment + two + crl + one) == two + one
    assert server_ca.certificates(b"\xef\xbb\xbf" + one.replace(b"\n", b"\r\n")) == one
    padded = base64.encodebytes(ssl.PEM_cert_to_DER_cert(one.decode()) + KEY)    # bytes after it, inside the block
    assert server_ca.certificates(begin + padded + end) == one
    for data in (one + KEY, KEY + one, one + KEY.replace(b"PRIVATE", b"RSA PRIVATE")):
        with pytest.raises(ValueError, match="private key"):
            server_ca.certificates(data)
    for data in (one + two[:60], one + b"-----BEGIN CERT", crl, b""):
        with pytest.raises(ValueError, match="no complete"):
            server_ca.certificates(data)
    with pytest.raises(ValueError, match="cannot be read"):
        server_ca.certificates(begin + base64.encodebytes(KEY) + end)


def _named(pki) -> Path:
    source = config.paths().etc / "ca-named.pem"
    _database_xml(5432, "x", source)
    shutil.copyfile(pki.server["ca"], source)
    return source


def _apply_says(monkeypatch) -> str:
    """What features apply's database step says, with the parts around the copy stood in."""
    monkeypatch.setattr(executor, "_ensure_service_spool_parent", lambda: None)
    monkeypatch.setattr(executor, "_ensure_root_audit_spool", lambda: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: None)
    with pytest.raises(apply.ApplyError) as said:
        apply.execute([apply.Action("enterprise_db", "on")], run=lambda command: None)
    return str(said.value)


def _temporaries() -> list[str]:
    return [p.name for p in server_ca.path().parent.glob(".db-ca.pem.*.tmp")]


def test_a_full_disk_is_a_fail_line(pki, monkeypatch):
    source = _named(pki)
    server_ca.sync(str(source))
    kept = server_ca.path().read_bytes()

    def full(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(server_ca.os, "fsync", full)
    with pytest.raises(RoleCheckError, match="could not be written"):
        server_ca.sync(str(source))
    assert "No space left" in _apply_says(monkeypatch)
    assert server_ca.path().read_bytes() == kept and _temporaries() == []


def test_a_folder_at_the_copys_name_is_named(pki, monkeypatch):
    source = _named(pki)
    server_ca.path().mkdir()
    with pytest.raises(RoleCheckError, match="is a folder: remove it"):
        server_ca.sync(str(source))
    assert "db-ca.pem is a folder" in _apply_says(monkeypatch)
    with pytest.raises(RoleCheckError, match="could not be removed"):
        server_ca.remove()
    assert _temporaries() == []


def test_a_killed_runs_temporary_file_goes_at_the_next_one(pki):
    import fcntl

    source = _named(pki)
    child = os.fork()
    if child == 0:
        server_ca.os.fsync = lambda _fd: os.kill(os.getpid(), signal.SIGKILL)
        server_ca.sync(str(source))
        os._exit(0)
    os.waitpid(child, 0)
    assert len(_temporaries()) == 1
    held = server_ca.path().with_name(".db-ca.pem.0123456789ab.tmp")    # a running apply's, locked
    with held.open("wb") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        server_ca.sync(str(source))
        assert _temporaries() == [held.name]
    server_ca.sync(str(source))
    assert _temporaries() == []


def test_a_running_writes_temporary_file_is_not_a_leftover(pki, monkeypatch):
    source, real = _named(pki), os.fsync
    seen: list[list[str]] = []      # the temporary files left after another run cleared, at each sync

    def meanwhile(fd):
        folder = os.open(server_ca.path().parent, os.O_RDONLY)
        try:
            server_ca._clear_leftovers(folder)
        finally:
            os.close(folder)
        seen.append(_temporaries())
        real(fd)

    server_ca.path().parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server_ca.os, "fsync", meanwhile)
    server_ca.sync(str(source))
    assert len(seen[0]) == 1 and server_ca.problem() is None


@pytest.mark.parametrize("mode", ["remote", "local"])
def test_the_remote_outage_rows_advice_names_features_apply(pki, monkeypatch, mode):
    server_ca.sync(str(_named(pki)))
    monkeypatch.setattr("spoolwarden.enterprise.store.get",
                        lambda process: SimpleNamespace(health=lambda: {"connected": False}))
    monkeypatch.setattr(probes.audit_spool, "check_service_spool_parent", lambda: None)
    if mode == "local":
        path = conninfo.database_xml_path()
        path.write_text(path.read_text().replace('mode="remote"', 'mode="local"'))
    row = summary.status_row()
    assert "unreachable" in row["text"], row
    assert ("features apply" in row["fix"]) is (mode == "remote"), row
