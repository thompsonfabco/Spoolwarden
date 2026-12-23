"""T06-8, D687 (B): abandon after a kill at any step of folding a log, the advice of a frozen record, and what abandon
writes out to disk. Made-up folders and units; the database is test_w01_t06_6's stand-in."""
from __future__ import annotations

import os
import sqlite3

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import Database, _dump, _interrupted, database  # noqa: F401 - database is a fixture

from spoolwarden import datastore_mode as dm, hostlayout, safe_fs
from spoolwarden.enterprise.store import conversion_files as files
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_replay

WAL = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("CREATE TABLE t (v)")
db.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(500)])
db.commit()
os._exit(0)
"""     # a writer that dies with everything still in its log


def _with_log(path) -> None:
    import subprocess
    import sys

    subprocess.run([sys.executable, "-c", WAL, str(path)], check=True)
    assert path.with_name(path.name + "-wal").stat().st_size


def _die(*_a, **_kw):
    os._exit(9)


def _kill_at(step: str) -> None:
    """In the child that converts: end the process at this step of folding a log, as a kill would."""
    replace, unlink = safe_fs.replace, safe_fs.unlink_at

    def renamed(dir_fd, source, target, **kw):
        if source.endswith(files.PENDING_SUFFIX):
            if step == "before the rename":
                _die()
            replace(dir_fd, source, target, **kw)
            if step == "after the rename":
                _die()
            return None
        return replace(dir_fd, source, target, **kw)

    def removed(dir_fd, name):
        unlink(dir_fd, name)
        if step == "after the log is removed" and name.endswith("-wal"):
            _die()

    safe_fs.replace, safe_fs.unlink_at = renamed, removed
    if step == "in the replay":
        conversion_replay.Stage.close = _die


STEPS = ("in the replay", "before the rename", "after the rename", "after the log is removed")     # where the kill lands


@posix_only
@pytest.mark.parametrize("step", STEPS)
def test_a_kill_while_a_log_is_folded_leaves_no_copy_after_abandon(hub, database, tmp_path, monkeypatch, step):
    monkeypatch.setattr(conversion_replay, "_WORK", str(tmp_path))
    left = tmp_path / f"{conversion_replay._PREFIX}left"     # what a replay run by root leaves when it is killed
    left.mkdir()
    (left / "db").write_text("a copy of a store")
    store = hub.state / "queue.db"
    _with_log(store)
    units = Units(hostlayout.HUB_UNIT)
    child = os.fork()
    if not child:
        try:
            _kill_at(step)
            with freezer.conversion(hub, work=tmp_path / "work", siem_targets=(), dump=_dump, run=units.run,
                                    is_active=units.active, proc_root=tmp_path / "none"):
                pass
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9, "the step was not reached"
    units.running = set()       # the child's units are its own memory: they are stopped
    recovery.abandon(run=units.run, is_active=units.active)
    assert not list(tmp_path.rglob(f"*{files.PENDING_SUFFIX}"))
    assert not left.exists()
    assert not (tmp_path / "work").is_dir() or not list((tmp_path / "work").iterdir())
    db = sqlite3.connect(store)
    assert db.execute("SELECT count(*), sum(v) FROM t").fetchone() == (500, sum(range(500)))
    assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    db.close()


def _frozen(hub, database, tmp_path, answer: str, changed: bool):
    """A run the boot check found dead, with this answer of the database."""
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.answer = answer
    if changed:
        (hub.state / "a.xml").write_text("<outside/>")
    dm.check_start()
    assert dm.read_mode().reason == "migration_interrupted"
    return run, units


@posix_only
def test_after_the_commit_the_advice_names_resume_alone(hub, database, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import activation, conversion_import, datastore_rebind

    run, units = _frozen(hub, database, tmp_path, dm.DB_ROW, False)
    action = dm.read_mode().action
    assert "--resume" in action and "--abandon" not in action
    for refusing in (lambda: dm.revalidate(probe=lambda p: (dm.DB_ROW, "")), lambda: datastore_rebind._record("")):
        with pytest.raises(dm.DatastoreRefused) as told:     # the other commands give the same advice
            refusing()
        assert told.value.action == action
    with pytest.raises(freezer.FreezeRefused):
        recovery.abandon(run=units.run, is_active=units.active)
    published = []      # run ids the record was written for
    monkeypatch.setattr(conversion_import, "journalled_pruned", lambda owner, run_id: [4, 9])
    monkeypatch.setattr(activation, "publish", lambda owner, run: published.append(run.run_id))
    assert recovery.resume(activate=lambda handover: None).pruned == [4, 9] and published == [run.run_id]


@posix_only
def test_after_a_source_changed_the_advice_names_abandon_alone(hub, database, tmp_path):
    _run, units = _frozen(hub, database, tmp_path, dm.DB_NO_ROW, True)
    action = dm.read_mode().action
    assert "--abandon" in action and "--resume" not in action
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active)
    assert refused.value.code == "changed"
    recovery.abandon(run=units.run, is_active=units.active)
    assert dm.read_mode().mode == dm.LEGACY_SPLIT


@posix_only
def test_without_an_answer_the_advice_starts_with_the_database(hub, database, tmp_path):
    _run, units = _frozen(hub, database, tmp_path, dm.DB_NO_ANSWER, False)
    action = dm.read_mode().action
    assert action.startswith("make the database answer") and "--resume" in action
    with pytest.raises(freezer.FreezeRefused):
        recovery.resume(run=units.run, is_active=units.active)
    database.answer = dm.DB_NO_ROW
    recovery.resume(run=units.run, is_active=units.active)


@posix_only
def test_advice_noted_for_an_earlier_record_is_not_shown(hub, database, tmp_path):
    _frozen(hub, database, tmp_path, dm.DB_ROW, False)
    with dm.record_lock():
        dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="migration_interrupted"))
    assert dm.read_mode().action == dm.RECORD_ACTIONS["migration_interrupted"]


@posix_only
def test_abandon_writes_out_the_file_systems_it_wrote_to_and_no_other(hub, database, tmp_path, monkeypatch):
    """A slow foreign disk is not waited for: no sync of every disk, one syncfs per file system of a folder written."""
    (hub.state / "gone.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    (hub.state / "gone.xml").unlink()
    flushed: list[tuple[int, bool, bool]] = []      # (device, source restored, run file gone) at each syncfs

    class Libc:
        def syncfs(self, fd):
            flushed.append((os.fstat(fd).st_dev, (hub.state / "gone.xml").exists(), not freezer.run_file().exists()))
            return 0

    monkeypatch.setattr(recovery.ctypes, "CDLL", lambda *a, **k: Libc())
    monkeypatch.setattr(os, "sync", lambda: pytest.fail("every disk was waited for"))
    recovery.abandon(run=units.run, is_active=units.active)
    device = os.stat(hub.state).st_dev
    assert flushed == [(device, True, False), (device, True, True)]
