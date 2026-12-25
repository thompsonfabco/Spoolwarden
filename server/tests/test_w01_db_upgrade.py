"""`enterprise db upgrade` and `db start`: what the upgrade has to carry to the new cluster, and what a start that fails
says. No PostgreSQL: the commands and the database are stand-ins."""
from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode, perms
from spoolwarden.apply import executor, systemd_units
from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise import store as store_mod
from spoolwarden.enterprise.store import admin_ops, cluster, datastore_rebind, render, restore

# the database.xml of a Hub on a local PostgreSQL 16
DATABASE_XML = ('<enterprise-database version="1"><server mode="local" cluster="spoolwarden" major="16" '
                'socket_dir="/run/spoolwarden-db" port="5433" dbname="spoolwarden"/></enterprise-database>\n')


class Upgrade:
    """A 16 to 18 upgrade with stand-ins; `steps` holds the commands and database steps in order."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp                                          # holds etc/ and backups/
        self.db_xml = tmp / "etc/enterprise/database.xml"       # the file the upgrade rewrites
        self.db_xml.parent.mkdir(parents=True)
        self.db_xml.write_text(DATABASE_XML, encoding="utf-8")
        self.steps: list[str] = []                              # what ran, in order
        monkeypatch.setattr(config, "paths",
                            lambda: SimpleNamespace(etc=tmp / "etc", state=tmp / "state", web=tmp / "web"))
        monkeypatch.setattr(cluster, "cluster_info", lambda: cluster.ClusterInfo(
            16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True))
        for name in ("ensure_running", "reapply_config"):
            monkeypatch.setattr(cluster, name, lambda: None)
        monkeypatch.setattr(cluster, "check_config_drift", lambda: [])
        monkeypatch.setattr(restore, "dump_to_file", lambda out, *, conn=None: out.write_bytes(b"PGDMP") and None)
        monkeypatch.setattr(render, "apply_manifest", lambda conn: self.steps.append("apply_manifest"))
        monkeypatch.setattr(render, "check_rls_gate", lambda conn: None)
        monkeypatch.setattr(store_mod, "reset_for_tests", lambda: None)
        monkeypatch.setattr(store_mod, "get", lambda proc="helper": SimpleNamespace(
            health=lambda: self.steps.append("health") or {"connected": True}))
        monkeypatch.setattr(admin_ops, "_emit_root_event", lambda kind, data, **kw: None)

    def command(self, cmd, **kw):
        self.steps.append(" ".join(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run(self):
        conn = SimpleNamespace(commit=lambda: None, rollback=lambda: None, close=lambda: None)
        return admin_ops.db_upgrade(target_major=18, backups_dir=self.tmp / "backups", database_xml=self.db_xml,
                                    run=self.command, installed_majors_fn=lambda: [16, 18], owner_conn=conn,
                                    list_clusters_fn=lambda: [{"major": 16, "name": "spoolwarden", "port": 5433,
                                                               "status": "online"}])

    def at(self, start: str) -> int:
        return next(i for i, s in enumerate(self.steps) if s.startswith(start))


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    return Upgrade(tmp_path, monkeypatch)


def _converted(monkeypatch, mode: str) -> datastore_mode.Record:
    """The record of a Hub converted to PostgreSQL, in `mode`."""
    record = datastore_mode.Record(mode=mode, generation=3, cutover_id="c1", database_name="spoolwarden",
                                   system_identifier="1111", epoch=2)
    monkeypatch.setattr(datastore_mode, "read_mode",
                        lambda path=None: datastore_mode.ModeState(mode, record=record))
    return record


def test_an_upgrade_binds_the_record_to_the_new_cluster(upgrade, monkeypatch):
    record = _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    bound: list[tuple] = []
    monkeypatch.setattr(datastore_mode, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(datastore_rebind, "bind_above",
                        lambda name, expected: bound.append((name, expected)) or upgrade.steps.append("bind"))
    upgrade.run()
    assert bound == [("spoolwarden", record)]
    assert upgrade.at("pg_upgradecluster") < upgrade.at("bind") < upgrade.at("health")


def test_an_upgrade_stops_before_anything_when_the_record_is_not_in_force(upgrade, monkeypatch):
    _converted(monkeypatch, datastore_mode.RECOVERY_REQUIRED)
    with pytest.raises(datastore_mode.DatastoreRefused):
        upgrade.run()
    assert not any(s.startswith(("systemctl stop", "pg_upgradecluster")) for s in upgrade.steps)


def test_the_rewritten_database_xml_keeps_the_services_group(upgrade, monkeypatch):
    applied: list[str] = []
    monkeypatch.setattr(perms, "supported", lambda: True)
    monkeypatch.setattr(perms, "apply", lambda key, fd: applied.append(key))
    upgrade.run()
    assert applied == ["etc/enterprise/database.xml"]


def test_the_units_and_the_core_limit_follow_the_new_cluster(upgrade, monkeypatch):
    root = upgrade.tmp / "root"                                 # where the drop-ins of this test are
    under = lambda _root, path: root / str(path).lstrip("/")
    monkeypatch.setattr(systemd_units, "_under", under)
    monkeypatch.setattr(executor, "_under", under)
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_NO_SYSTEMD", raising=False)
    modes: list[tuple[int, str]] = []
    monkeypatch.setattr(cluster, "set_start_conf", lambda major, mode: modes.append((major, mode)))
    hub = under(None, systemd_units.ENTERPRISE_DB_DROPIN.format(unit="filament-kit.service"))
    hub.parent.mkdir(parents=True)
    hub.write_text(systemd_units.enterprise_db_dropin_text("filament-kit.service", major=16), encoding="utf-8")
    upgrade.run()
    assert "postgresql@18-spoolwarden.service" in hub.read_text(encoding="utf-8")
    core = under(None, systemd_units.POSTGRES_CORE_DROPIN.format(major=18))
    assert core.read_text(encoding="utf-8") == systemd_units.postgres_core_dropin_text()
    assert modes == [(16, "manual")]
    assert upgrade.at("systemctl daemon-reload") < upgrade.at("systemctl restart postgresql@18-spoolwarden")
    assert "systemctl disable postgresql@16-spoolwarden.service" in upgrade.steps
    assert "systemctl enable postgresql@18-spoolwarden.service" in upgrade.steps


@pytest.mark.parametrize("ours", [True, False], ids=["installed-by-us", "not-ours"])
def test_the_install_record_goes_to_the_new_cluster(upgrade, monkeypatch, ours):
    record = {"installed_packages": "postgresql-16 postgresql-common", "preexisting_packages": ""}
    written: list[tuple] = []
    monkeypatch.setattr(cluster, "read_marker", lambda major: record if ours and major == 16 else None)
    monkeypatch.setattr(cluster, "write_marker", lambda major, **kw: written.append((major, kw)))
    upgrade.run()
    assert written == ([(18, {"installed_packages": ["postgresql-16", "postgresql-common"],
                              "preexisting_packages": []})] if ours else [])


def test_a_start_that_fails_says_what_to_do(monkeypatch, capsys):
    def fail(**kw):
        raise subprocess.CalledProcessError(1, ["systemctl", "start", "postgresql@16-spoolwarden.service"])

    monkeypatch.setattr(admin_ops, "read_database_config", lambda path=None: None)
    monkeypatch.setattr(cluster, "start_cluster", fail)
    monkeypatch.setattr(cluster, "cluster_info", lambda: cluster.ClusterInfo(
        16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), False, True))
    said: list[str] = []
    assert db_cli._cmd_db_start(err_line=said.append, audit_fn=lambda kind, data: None) == 1
    assert "journalctl -u postgresql@16-spoolwarden.service" in said[0]
    assert "enterprise db start" in said[0]
