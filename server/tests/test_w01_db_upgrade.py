"""`enterprise db upgrade` and `db start`: what the upgrade has to carry to the new cluster, and what a start that fails
says. No PostgreSQL: the commands and the database are stand-ins."""
from __future__ import annotations

import contextlib
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode, hostlayout, perms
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
        self.on_dump = lambda: None                             # what the pre-upgrade dump does to the record
        self.answers: dict[str, str] = {}                       # stdout by a word the command holds
        self.fails = ""                                         # the command that fails starts with this
        self.on_command = lambda line: None                     # looks around while a command runs
        monkeypatch.setattr(config, "paths",
                            lambda: SimpleNamespace(etc=tmp / "etc", state=tmp / "state", web=tmp / "web"))
        monkeypatch.setattr(cluster, "cluster_info", lambda: cluster.ClusterInfo(
            16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True))
        for name in ("ensure_running", "reapply_config"):
            monkeypatch.setattr(cluster, name, lambda: None)
        monkeypatch.setattr(cluster, "check_config_drift", lambda: [])
        monkeypatch.setattr(restore, "dump_to_file",
                            lambda out, *, conn=None: (out.write_bytes(b"PGDMP"), self.on_dump())[1])
        monkeypatch.setattr(render, "apply_manifest", lambda conn: self.steps.append("apply_manifest"))
        monkeypatch.setattr(render, "check_rls_gate", lambda conn: None)
        monkeypatch.setattr(store_mod, "reset_for_tests", lambda: None)
        monkeypatch.setattr(store_mod, "get", lambda proc="helper": SimpleNamespace(
            health=lambda: self.steps.append("health") or {"connected": True}))
        monkeypatch.setattr(admin_ops, "_emit_root_event", lambda kind, data, **kw: None)

    def command(self, cmd, **kw):
        line = " ".join(cmd)
        if "psql" in cmd:                                       # the database and the first words of what it is fed
            sql = kw.get("input") or ""
            verb = next((v for v in ("GRANT EXECUTE ON FUNCTION %s TO", "REVOKE EXECUTE ON FUNCTION %s FROM")
                         if f"format('{v} PUBLIC'" in sql), None)
            line = f"psql {cmd[cmd.index('-d') + 1]} " + ("bootstrap" if "CREATE ROLE" in sql else    # it revokes too
                                                          verb.split()[0] if verb else sql.strip())
        self.steps.append(line)
        self.on_command(line)
        out = next((v for k, v in self.answers.items() if k in line), "")
        if "aclexplode" in line:                                # postgres was never bootstrapped: still open
            out = "t\n" if line.startswith("psql postgres ") else "f\n"
        if "datallowconn" in line:
            out = "t|postgres\nt|spoolwarden\nf|spoolwarden_before_restore\n"
        failed = bool(self.fails) and line.startswith(self.fails)
        return SimpleNamespace(returncode=int(failed), stdout=out, stderr="it broke" if failed else "")

    def run(self, **kw):
        conn = SimpleNamespace(commit=lambda: None, rollback=lambda: None, close=lambda: None)
        kw.setdefault("list_clusters_fn", lambda: [{"major": 16, "name": "spoolwarden", "port": 5433,
                                                    "status": "online"}])
        return admin_ops.db_upgrade(target_major=18, backups_dir=self.tmp / "backups", database_xml=self.db_xml,
                                    run=self.command, installed_majors_fn=lambda: [16, 18], owner_conn=conn, **kw)

    def at(self, start: str) -> int:
        return next(i for i, s in enumerate(self.steps) if s.startswith(start))


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    return Upgrade(tmp_path, monkeypatch)


def _converted(monkeypatch, mode: str) -> datastore_mode.Record:
    """The record of a Hub converted to PostgreSQL, in `mode`."""
    record = datastore_mode.Record(mode=mode, generation=3, cutover_id="c1", database_name="spoolwarden",
                                   system_identifier="1111", epoch=2)
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode._state_of(record))
    return record


def _bind(monkeypatch, upgrade) -> list[tuple]:
    """bind_above as a stand-in; returns what it was called with."""
    bound: list[tuple] = []
    monkeypatch.setattr(datastore_rebind, "bind_above",
                        lambda name, expected: bound.append((name, expected)) or upgrade.steps.append("bind"))
    return bound


def _dump_changes(upgrade, monkeypatch, record: datastore_mode.Record, **fields) -> datastore_mode.Record:
    """The pre-upgrade dump leaves `record` with `fields` changed, as the real one raises its epoch."""
    later = replace(record, **fields)
    upgrade.on_dump = lambda: monkeypatch.setattr(datastore_mode, "read_mode",
                                                  lambda path=None: datastore_mode._state_of(later))
    return later


def test_an_upgrade_binds_the_record_to_the_new_cluster(upgrade, monkeypatch):
    record = _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    later = _dump_changes(upgrade, monkeypatch, record, epoch=record.epoch + 2)
    bound = _bind(monkeypatch, upgrade)
    upgrade.run()
    assert bound == [("spoolwarden", later)]
    assert upgrade.at("pg_upgradecluster") < upgrade.at("bind") < upgrade.at("health")


def test_an_upgrade_binds_nothing_when_more_than_the_epoch_changed(upgrade, monkeypatch):
    record = _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    _dump_changes(upgrade, monkeypatch, record, epoch=record.epoch + 2, generation=record.generation + 1)
    bound = _bind(monkeypatch, upgrade)
    with pytest.raises(admin_ops.AdminOpError, match="changed during the upgrade"):
        upgrade.run()
    assert not bound


def test_the_old_cluster_gives_the_emit_right_back_and_the_new_one_takes_it(upgrade):
    upgrade.run()
    ran = upgrade.steps
    moved = upgrade.at("pg_upgradecluster")
    granted = [s for s in ran[:moved] if s.endswith(" GRANT")]
    assert granted == ["psql spoolwarden GRANT", "psql spoolwarden_before_restore GRANT"]
    assert upgrade.at('psql postgres ALTER DATABASE "spoolwarden_before_restore" WITH ALLOW_CONNECTIONS true') < moved
    assert upgrade.at('psql postgres ALTER DATABASE "spoolwarden_before_restore" WITH ALLOW_CONNECTIONS false') < moved
    assert moved < upgrade.at("psql postgres bootstrap") < upgrade.at("apply_manifest")
    assert not any(s.endswith(" REVOKE") for s in ran)


def test_a_failed_pg_upgradecluster_takes_the_emit_right_again(upgrade):
    upgrade.fails = "pg_upgradecluster"
    with pytest.raises(admin_ops.AdminOpError, match="it broke"):
        upgrade.run()
    moved = upgrade.at("pg_upgradecluster")
    assert [s for s in upgrade.steps[moved:] if s.endswith(" REVOKE")] == [
        "psql spoolwarden REVOKE", "psql spoolwarden_before_restore REVOKE"]


def test_a_busy_transition_lock_stops_the_upgrade_before_anything(upgrade, monkeypatch):
    _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    _bind(monkeypatch, upgrade)
    held = datastore_mode.take_transition_lock()
    try:
        with pytest.raises(datastore_mode.TransitionBusy):
            upgrade.run()
    finally:
        held.release()
    assert not any(s.startswith(("systemctl stop", "pg_upgradecluster")) for s in upgrade.steps)


def test_the_transition_lock_is_held_over_the_upgrade_and_free_for_the_units(upgrade, monkeypatch):
    _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    _bind(monkeypatch, upgrade)
    free: dict[str, bool] = {}

    def look(line):
        if line.startswith(("pg_upgradecluster", stop, start)):
            try:
                datastore_mode.take_transition_lock().release()
                free[line] = True
            except datastore_mode.TransitionBusy:
                free[line] = False

    stop, start = f"systemctl stop {hostlayout.HUB_UNIT}", f"systemctl start {hostlayout.HUB_UNIT}"
    upgrade.on_command = look
    upgrade.run()
    assert free == {stop: False, "pg_upgradecluster -v 18 16 spoolwarden": False, start: True}


def _stopped_short(upgrade, monkeypatch, identifier: str):
    """A Hub whose upgrade died after pg_upgradecluster: database.xml names 18, the record the cluster 16."""
    record = _converted(monkeypatch, datastore_mode.ENTERPRISE_PG)
    monkeypatch.setattr(cluster, "cluster_info", lambda: cluster.ClusterInfo(
        18, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/18/spoolwarden"), True, True))
    upgrade.answers["pg_controldata"] = f"pg_control version number: 1300\nDatabase system identifier:  {identifier}\n"
    clusters = [{"major": major, "name": "spoolwarden", "port": port, "status": "online",
                 "data_dir": f"/var/lib/postgresql/{major}/spoolwarden"} for major, port in ((16, 5434), (18, 5433))]
    return record, lambda: upgrade.run(list_clusters_fn=lambda: clusters)


def test_a_rerun_finishes_an_upgrade_that_stopped_before_the_bind(upgrade, monkeypatch):
    record, rerun = _stopped_short(upgrade, monkeypatch, "1111")
    bound = _bind(monkeypatch, upgrade)
    result = rerun()
    assert (result.old_major, result.new_major, result.dump_path) == (16, 18, None)
    assert bound == [("spoolwarden", record)]
    assert not any(s.startswith("pg_upgradecluster") for s in upgrade.steps)
    assert (upgrade.at("psql postgres bootstrap") < upgrade.at("bind")
            < upgrade.at("systemctl disable postgresql@16-spoolwarden")
            < upgrade.at("systemctl stop postgresql@16-spoolwarden")
            < upgrade.at(f"systemctl start {hostlayout.HUB_UNIT}"))


def test_a_kept_old_cluster_that_the_record_does_not_name_is_not_an_unfinished_upgrade(upgrade, monkeypatch):
    _, rerun = _stopped_short(upgrade, monkeypatch, "2222")
    bound = _bind(monkeypatch, upgrade)
    with pytest.raises(admin_ops.AdminOpError, match="already on PostgreSQL 18"):
        rerun()
    assert not bound
    assert not any(s.startswith("systemctl") for s in upgrade.steps)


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
    monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
    modes: list[tuple[int, str]] = []
    monkeypatch.setattr(cluster, "set_start_conf", lambda major, mode: modes.append((major, mode)))
    hub = under(None, systemd_units.ENTERPRISE_DB_DROPIN.format(unit=systemd_units.ENTERPRISE_DB_UNITS[0]))
    hub.parent.mkdir(parents=True)
    hub.write_text(systemd_units.enterprise_db_dropin_text(systemd_units.ENTERPRISE_DB_UNITS[0], major=16), encoding="utf-8")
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


@pytest.mark.skipif(datastore_mode.windows(), reason="the upgrade's lock is a Linux Hub's")
def test_status_can_tell_that_the_upgrade_is_at_work(upgrade):
    seen: dict[str, bool] = {}    # whether the upgrade was marked, by the command that ran
    upgrade.on_command = lambda line: seen.setdefault(" ".join(line.split()[:2]), admin_ops.upgrade_running())
    upgrade.run()
    assert seen["systemctl stop"] and seen["pg_upgradecluster -v"] and seen["systemctl start"], seen
    assert not admin_ops.upgrade_running()


def test_the_run_after_a_failed_one_starts_the_hub_again(upgrade):
    upgrade.fails = "systemctl is-active"    # what an earlier run stopped is not active
    upgrade.run()
    assert upgrade.at("pg_upgradecluster") < upgrade.at(f"systemctl start {hostlayout.HUB_UNIT}")


@pytest.mark.parametrize("fails", ["", "pg_upgradecluster"], ids=["upgraded", "failed"])
def test_a_closed_database_is_open_for_pg_upgradecluster_and_closed_again(upgrade, fails):
    upgrade.fails = fails
    allow = 'psql postgres ALTER DATABASE "spoolwarden_before_restore" WITH ALLOW_CONNECTIONS '
    closed = [True]                                  # the kept copy, as PostgreSQL would answer for it
    during: list[bool] = []                          # whether it was closed while pg_upgradecluster ran
    ran = upgrade.command

    def command(cmd, **kw):
        res = ran(cmd, **kw)
        line = upgrade.steps[-1]
        if line.startswith(allow):
            closed[0] = line.endswith("false;")
        elif line.startswith("pg_upgradecluster"):
            during.append(closed[0])
        elif "datallowconn" in line:
            res.stdout = f"t|postgres\nt|spoolwarden\n{'f' if closed[0] else 't'}|spoolwarden_before_restore\n"
        return res

    upgrade.command = command
    with contextlib.suppress(admin_ops.AdminOpError):
        upgrade.run()
    assert during == [False] and closed == [True]


def test_the_kept_copy_a_killed_upgrade_left_open_is_closed_after_the_next_one(upgrade):
    kept = 'psql postgres ALTER DATABASE "spoolwarden_before_restore" WITH ALLOW_CONNECTIONS false;'
    ran = upgrade.command

    def command(cmd, **kw):
        res = ran(cmd, **kw)
        if "datallowconn" in upgrade.steps[-1]:
            res.stdout = "t|postgres\nt|spoolwarden\nt|spoolwarden_before_restore\n"
        return res

    upgrade.command = command
    upgrade.run()
    assert kept in upgrade.steps[upgrade.at("pg_upgradecluster"):]


def _kept_open(upgrade) -> str:
    """The kept copy answers as open; the statement that closes it."""
    ran = upgrade.command

    def command(cmd, **kw):
        res = ran(cmd, **kw)
        if "datallowconn" in upgrade.steps[-1]:
            res.stdout = "t|postgres\nt|spoolwarden\nt|spoolwarden_before_restore\n"
        return res

    upgrade.command = command
    return 'psql postgres ALTER DATABASE "spoolwarden_before_restore" WITH ALLOW_CONNECTIONS false;'


def test_the_run_that_finishes_a_stopped_upgrade_closes_the_kept_copy(upgrade, monkeypatch):
    _, rerun = _stopped_short(upgrade, monkeypatch, "1111")
    _bind(monkeypatch, upgrade)
    closed = _kept_open(upgrade)
    rerun()
    assert closed in upgrade.steps


def test_closing_a_database_that_was_found_open_is_said(upgrade):
    closed, said = _kept_open(upgrade), []
    upgrade.run(say=said.append)
    assert closed in upgrade.steps
    assert any("spoolwarden_before_restore" in line and "ALLOW_CONNECTIONS true" in line for line in said), said
    assert any("psql -h /run/spoolwarden-db -p " in line for line in said), said    # where the Hub's cluster listens
