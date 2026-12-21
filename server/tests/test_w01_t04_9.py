"""W01 T04-9 (AT04-9): the restore drill writes only to a throwaway target its own run created. The proof is the identity
the run started that cluster with, never a name. No database server: the connection, the cluster and the load are
stand-ins."""
from __future__ import annotations

import os
import stat
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import datastore_epoch, drill, restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.restore import verifier

OURS = "1" * 32             # made-up identity of this drill run
OTHER = "2" * 32            # made-up identity of another run's cluster
LIVE = "live-system"        # made-up system identifier of the live cluster
SCRATCH = "scratch-system"  # made-up system identifier of the drill's cluster


class Target:
    """A server as the identity check reads it."""

    def __init__(self, held, system=SCRATCH):
        self.held = held        # the run identity the server was started with, None for any other server
        self.system = system    # what pg_control_system answers
        self.asked = ""         # the last statement
        self.statements = []    # every statement, to show none writes

    def cursor(self):
        return nullcontext(self)

    def close(self):
        pass

    def execute(self, statement, params=None):
        self.asked = statement
        self.statements.append(statement)

    def fetchone(self):
        return (self.system,) if "pg_control_system" in self.asked else (self.held,)


def _serve(monkeypatch, target: Target, hub: str = dm.ENTERPRISE_PG) -> None:
    """A Hub in mode `hub` whose live record names LIVE; every connection reaches `target`."""
    state = SimpleNamespace(mode=hub, record=SimpleNamespace(system_identifier=LIVE))
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    monkeypatch.setattr(verifier, "_connect", lambda conninfo, autocommit: target)


@pytest.mark.parametrize("held,system", [
    (None, LIVE),      # the live database
    (None, SCRATCH),   # a foreign server
    (OTHER, SCRATCH),  # another run's cluster
    (OURS, LIVE),      # the live cluster, however it came to hold the identity
])
def test_a_live_or_foreign_target_is_refused_by_reading_only(monkeypatch, held, system):
    target = Target(held, system)
    _serve(monkeypatch, target)
    with pytest.raises(StoreError, match="drill target refused"):
        restore.verify_drill_identity("any name", OURS)
    assert all(statement.startswith("SELECT ") for statement in target.statements)


def test_the_cluster_this_run_started_is_accepted(monkeypatch):
    _serve(monkeypatch, Target(OURS))
    restore.verify_drill_identity("any name", OURS)


@pytest.mark.parametrize("run_id", ["", "x'; --", "spoolwarden"])
def test_an_identity_of_another_shape_never_passes(monkeypatch, run_id):
    _serve(monkeypatch, Target(run_id))
    with pytest.raises(StoreError, match="drill target refused"):
        restore.verify_drill_identity("any name", run_id)
    with pytest.raises(StoreError, match="drill target refused"):
        restore.drill_identity_guard(run_id)


def test_the_bootstrap_checks_the_identity_before_its_first_write(tmp_path, monkeypatch):
    """The server is started with the run's identity and the guard is ahead of the script, in the same session."""
    seen: dict = {}

    def fake_cmd(argv, *, label, input_text=None, **_k):
        seen[label] = (list(argv), input_text)

    monkeypatch.setattr(drill, "_run_pg_cmd", fake_cmd)
    monkeypatch.setattr(drill, "_postgres_uid_gid", lambda: None)
    monkeypatch.setattr(restore, "find_pg_binary", lambda tool, **_k: Path(tool))
    drill._bootstrap_throwaway_cluster(tmp_path / "d", run_id=OURS)
    start, _none = seen["pg_ctl start"]
    assert f"-c {restore.DRILL_RUN_SETTING}={OURS} " in start[start.index("-o") + 1]
    argv, script = seen["bootstrap"]
    assert "ON_ERROR_STOP=1" in argv
    assert script.startswith(restore.drill_identity_guard(OURS))


@pytest.mark.skipif(os.name == "nt", reason="no postgres account on Windows")
def test_the_server_log_is_made_for_postgres_before_the_start(tmp_path, monkeypatch):
    owners: dict = {}
    at_start: list = []

    def fake_cmd(argv, *, label, **_k):
        if label == "pg_ctl start":
            log_file = Path(argv[argv.index("-l") + 1])
            at_start.append((log_file.is_file(), owners.get(log_file), stat.S_IMODE(log_file.parent.stat().st_mode)))

    monkeypatch.setattr(drill, "_run_pg_cmd", fake_cmd)
    monkeypatch.setattr(drill, "_postgres_uid_gid", lambda: (123, 456))
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: owners.__setitem__(Path(path), (uid, gid)))
    monkeypatch.setattr(restore, "find_pg_binary", lambda tool, **_k: Path(tool))
    drill._bootstrap_throwaway_cluster(tmp_path / "d", run_id=OURS)
    assert at_start == [(True, (123, 456), 0o711)]


@pytest.mark.parametrize("mode,hub", [
    (dm.ENTERPRISE_PG, dm.ENTERPRISE_PG),  # a converted Hub's archive: the load
    ("", dm.LEGACY_SPLIT),                 # an older archive on a Hub not converted: restore.run
])
@pytest.mark.parametrize("system", [LIVE, SCRATCH])       # the live database, and a foreign server
def test_a_drill_pointed_elsewhere_neither_loads_restores_nor_raises(monkeypatch, tmp_path, mode, hub, system):
    calls: list[str] = []
    _serve(monkeypatch, Target(None, system), hub)
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(tmp_path / "base"))
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    restore.manifest_sidecar_path(dump).write_bytes(b"x")
    monkeypatch.setattr(drill, "last_result", lambda: None)
    monkeypatch.setattr(drill, "_save_last_result", lambda result: None)
    monkeypatch.setattr(drill, "_make_socket_dir", lambda drill_dir: drill_dir / "sock")
    monkeypatch.setattr(drill, "_bootstrap_throwaway_cluster",
                        lambda d, s, run_id: (d / "pgdata", "host", 5432, False))
    monkeypatch.setattr(drill, "_stop_throwaway_cluster", lambda pgdata, as_postgres: None)
    for name, value in {
        "default_live_conninfo": lambda role: "live",
        "pending_marker": lambda: None,
        "_restore_pending_row_state": lambda conninfo: False,
        "read_dump_manifest": lambda sidecar: SimpleNamespace(mode=mode),
        "make_conninfo": lambda **params: params["user"],
        "verify_drill_archive": lambda *args, **kwargs: calls.append("load"),
        "run": lambda *args, **kwargs: calls.append("restore"),
        "record_drill_event": lambda **event: None,
    }.items():
        monkeypatch.setattr(restore, name, value)
    monkeypatch.setattr(datastore_epoch, "record_epoch", lambda required: calls.append("raise"))
    result, restored = drill._drill(dump)
    assert not result.ok and "drill target refused" in result.reason, result
    assert restored is None and calls == []


def _leftover(base: Path, digit: str, *, lock: bool = True) -> Path:
    """A folder as a killed drill leaves it."""
    folder = base / f"spoolwarden-drill-{digit * 16}"
    (folder / "pgdata").mkdir(parents=True)
    (folder / "restore-work").mkdir()
    (folder / "restore-work" / "opened.dump").write_bytes(b"x")
    if lock:
        (folder / "drill.lock").write_bytes(b"")
    return folder


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="leftovers are removed only where /proc names a server")
def test_only_a_dead_drills_folder_is_removed(tmp_path):
    dead = _leftover(tmp_path, "a")
    unproven = _leftover(tmp_path, "b", lock=False)
    living = _leftover(tmp_path, "c", lock=False)
    held = drill._hold_drill_lock(living)
    foreign = tmp_path / "spoolwarden-drill-mine"
    foreign.mkdir()
    (foreign / "drill.lock").write_bytes(b"")
    try:
        drill._remove_earlier_drills(tmp_path)
        assert sorted(tmp_path.iterdir()) == sorted([unproven, living, foreign]), dead
    finally:
        os.close(held)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="leftovers are removed only where /proc names a server")
@pytest.mark.parametrize("ours", [True, False])  # the pid is the dead drill's server, or another process has it now
def test_a_dead_drills_server_is_stopped_before_its_folder_goes(tmp_path, monkeypatch, ours):
    dead = _leftover(tmp_path, "a")
    pgdata = dead / "pgdata"
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    monkeypatch.chdir(pgdata if ours else tmp_path)  # this process stands in for the server
    stopped: list = []

    def stop(path, *, as_postgres):
        stopped.append(path)
        (path / "postmaster.pid").unlink()

    monkeypatch.setattr(drill, "_stop_throwaway_cluster", stop)
    drill._remove_earlier_drills(tmp_path)
    assert stopped == ([pgdata] if ours else []) and not dead.exists()


def test_a_live_restore_stays_refused_on_a_converted_hub(monkeypatch):
    _serve(monkeypatch, Target(None, LIVE))
    assert restore.destination_refusal(target_conninfo="live").startswith("Restore refused for ENTERPRISE_PG")
