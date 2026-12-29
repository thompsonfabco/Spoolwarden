"""D676, F73: with a remote PostgreSQL server every account that connects reads the program's own copy of the CA file,
made at each apply from the file the owner named; verification is never weakened."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import sw_leftovers

from fakes import serving
from spoolwarden import apply, backup, config, perms
from spoolwarden.apply import executor
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import cluster, conninfo, server_ca
from spoolwarden.enterprise.store.errors import RoleCheckError
from spoolwarden.enterprise.store.health import pg_checks, probes, summary
from test_enterprise_pg_remote import _generate_tls_pki
from test_w01_inventory_access import USERNS, needs_accounts

TESTS = Path(__file__).resolve().parent     # this folder, where the namespace's driver is
ADDRESS = "127.0.0.2"                       # where the database server listens
EVERY = {"hub": "ok", "web": "ok", "inventory": "ok", "root": "ok"}    # each account connects


@pytest.fixture(scope="module")
def pki():
    """Two issuers: the server's CA and another one."""
    base = sw_leftovers.own(tempfile.mkdtemp(prefix="rca-pki-"))
    base.chmod(0o755)
    yield SimpleNamespace(server=_generate_tls_pki(base / "one", "pg.remote.test", []),
                          other=_generate_tls_pki(base / "two", "pg.remote.test", []))
    shutil.rmtree(base)


@pytest.fixture(scope="module")
def server(pki, pg_cluster):
    """A real PostgreSQL that speaks TLS on ADDRESS; its port."""
    base = sw_leftovers.own(tempfile.mkdtemp(prefix="rca-pg-"))
    data, port, bin_dir = base / "data", serving.free_port(), Path(pg_cluster.bin_dir)
    started = False
    try:
        subprocess.run([str(bin_dir / "initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "--no-sync",
                        "-E", "UTF8", "--locale=C"], check=True, capture_output=True, timeout=60)
        with (data / "postgresql.conf").open("a") as fh:
            fh.write(f"\nlisten_addresses = '{ADDRESS}'\nport = {port}\nunix_socket_directories = '{base}'\n"
                     f"ssl = on\nssl_cert_file = '{pki.server['server_crt']}'\nfsync = off\n"
                     f"ssl_key_file = '{pki.server['server_key']}'\nssl_min_protocol_version = 'TLSv1.3'\n")
        (data / "pg_hba.conf").write_text("local all all trust\nhostssl all all 127.0.0.0/8 trust\n")
        subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-l", str(base / "log"), "-w", "start"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=75)
        started = True
        roles = "".join(f"CREATE ROLE {role} LOGIN;" for role in conninfo.DEFAULT_ROLES.values())
        subprocess.run([str(bin_dir / "psql"), "-h", str(base), "-p", str(port), "-U", "postgres", "-d", "postgres",
                        "-v", "ON_ERROR_STOP=1", "-c", roles, "-c", "CREATE DATABASE sw"], check=True, capture_output=True, timeout=60)
        yield port
    finally:
        if started:
            subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "stop"],
                           capture_output=True, timeout=75)
        shutil.rmtree(base, ignore_errors=True)


def _drive(case: str, port: int, pki) -> dict:
    folder = Path(tempfile.mkdtemp(prefix="rca-"))
    folder.chmod(0o755)
    try:
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(TESTS.parent), str(TESTS), os.environ.get("PYTHONPATH", "")])}
        done = subprocess.run(
            [*USERNS, sys.executable, str(TESTS / "remote_ca_driver.py"), case, str(folder), str(port),
             str(pki.server["ca"]), str(pki.other["ca"])], env=env, capture_output=True, text=True, timeout=240)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))[7:])
    finally:
        shutil.rmtree(folder)


@needs_accounts
@pytest.mark.parametrize("case,named_opens", [
    ("documented", {"hub": False, "web": False, "inventory": False, "root": True}),
    ("settings", {"hub": True, "web": True, "inventory": False, "root": True}),
])
def test_every_account_connects_through_the_copy(server, pki, case, named_opens):
    got = _drive(case, server, pki)
    assert got["named_opens"] == named_opens                 # who could open the owner's file
    assert got["without_copy"]["root"].count("\n") == 0
    assert all("sudo spoolwarden features apply" in said for said in got["without_copy"].values())
    assert got["applied"] == "ok"
    assert got["copy"] == [0, 998, 0o644]
    assert got["copy_opens"] == {name: True for name in EVERY}
    assert got["connects"] == EVERY and got["again"] == EVERY
    assert got["named"] == ([0o600, 0o700] if case == "documented" else [0o644, 0o2750])    # left as they were


@needs_accounts
def test_a_wrong_missing_damaged_changed_or_linked_ca(server, pki):
    got = _drive("states", server, pki)
    assert got["same"] == [False, None]
    assert got["changed"] == {"differs": [True, None], "connects": EVERY}    # the copy holds until an apply
    wrong = got["changed_applied"]
    assert wrong["apply"] != "ok" and wrong["differs"] is False              # the owner connection refused it
    assert all("SSL error" in said for said in wrong["connects"].values()), wrong
    assert got["back"] == EVERY
    for name in ("damaged_source", "key_in_source", "missing_source"):
        assert "cannot be used" in got[name]["apply"] and got[name]["copy_kept"], name
    for name, word in (("missing_copy", "missing"), ("damaged_copy", "damaged")):
        assert all(word in said and "features apply" in said for said in got[name].values()), got[name]
    assert got["linked_copy"] == {"apply": "ok", "victim": "untouched", "link": False, "connects": EVERY}
    assert got["linked_source"] == {"apply": "ok", "connects": EVERY}


def _remote_hub(pki, *, source: Path | None = None) -> Path:
    """database.xml of a remote server in this test's settings folder, naming `source`."""
    etc = config.paths().etc
    source = source or etc / "ca-named.pem"
    (etc / "enterprise").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pki.server["ca"], source)
    (etc / "enterprise" / "database.xml").write_text(
        f'<enterprise-database version="1"><server mode="remote" host="pg.remote.test" hostaddr="{ADDRESS}" '
        f'port="5432" dbname="x" sslmode="verify-full" sslrootcert="{source.as_posix()}" auth="cert"/>'
        '</enterprise-database>')
    return source


@pytest.mark.skipif(os.name == "nt", reason="a remote database is a Linux Hub's")
def test_an_updated_hub_gets_the_copy_before_anything_connects(pki, monkeypatch):
    _remote_hub(pki)
    cmd_datastore._follow_server_ca()            # install.sh's first step after the new program
    assert server_ca.problem() is None
    server_ca.path().unlink()
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "0" * 64)     # an updated Hub has its master key
    seen = []
    monkeypatch.setattr(executor, "_step", lambda ex, a: seen.append(server_ca.problem()))
    monkeypatch.setattr(executor, "_enterprise_db", lambda *a, **kw: None)
    apply.execute([apply.Action("enterprise_key_mode", None), apply.Action("enterprise_db", "on")],
                  run=lambda command: None)
    assert seen == [None, None]                  # there already at the first action


def test_the_copy_has_its_row_and_stays_out_of_backups():
    assert perms.get("etc/enterprise/db-ca.pem") == perms.Perm("root", perms.KIT, 0o644)
    assert any("enterprise/db-ca.pem" in paths for paths in backup.EXCLUDE.values())


@pytest.mark.datastore_legacy_split
def test_checks_say_a_missing_copy_and_a_changed_file(pki, monkeypatch):
    source = _remote_hub(pki)
    store = SimpleNamespace(health=lambda: {"connected": server_ca.problem() is None})    # as the real store would be
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda process: store)
    notes = {}
    monkeypatch.setattr(probes.audit_spool, "check_service_spool_parent", lambda: None)    # no record refusal here
    monkeypatch.setattr(probes, "_read_ops_note_float", lambda store, name: notes.get(name))

    def rows():
        row = summary.status_row()
        return row["text"], row["fix"], [n["text"] for n in row.get("notes", ())]

    text, fix, _notes = rows()
    assert "CA certificate is missing or damaged" in text and "features apply" in fix
    server_ca.sync(str(source))
    assert not any("CA file differs" in n for n in rows()[2])
    shutil.copyfile(pki.other["ca"], source)
    assert any("CA file differs" in n for n in rows()[2])
    source.unlink()                              # this account cannot read it: what root's run noted
    assert not any("CA file differs" in n for n in rows()[2])
    notes["db_ca_differs"] = 1.0
    assert any("CA file differs" in n for n in rows()[2])


@pytest.mark.datastore_legacy_split
def test_maintenance_notes_whether_the_named_file_differs(pki, pg_store, tmp_path, monkeypatch):
    source = tmp_path / "ca-named.pem"
    shutil.copyfile(pki.server["ca"], source)
    server_ca.sync(str(source))
    monkeypatch.setattr(pg_checks, "_read_database_xml",
                        lambda: {"mode": "remote", "server": {"sslrootcert": str(source)}, "roles": {}})
    monkeypatch.setattr(probes, "_default_process", lambda: "helper")
    for ca, want in ((pki.server, 0.0), (pki.other, 1.0)):
        shutil.copyfile(ca["ca"], source)
        pg_checks.run_maintenance()
        assert probes._read_ops_note_float(pg_store["helper"], "db_ca_differs") == want
