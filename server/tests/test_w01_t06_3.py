"""T06-3: the freeze and the verified snapshot. AT06-3: a held file names its holder, and a writer is refused under
MIGRATING. Made-up folders, units and process list; no real service is touched."""
from __future__ import annotations

import os
import signal
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.import_adapters import core

posix_only = pytest.mark.skipif(os.name == "nt", reason="transition locks and /proc are POSIX")  # marker for those


class Units:
    """systemctl over a set of running units."""

    def __init__(self, *running: str):
        self.running = set(running)     # units that are active
        self.calls: list[tuple] = []    # (verb, unit) in order

    def run(self, command: list[str]) -> None:
        verb, unit = command[1], command[2]
        self.calls.append((verb, unit))
        (self.running.add if verb == "start" else self.running.discard)(unit)

    def active(self, unit: str) -> bool:
        return unit in self.running


@pytest.fixture
def hub(tmp_path):
    """Source folders and a LEGACY_SPLIT record of their own."""
    own = pytest.MonkeyPatch()     # undone here, before the database harness looks at the record
    try:    # undone also when the set-up fails: the tests after this one would share its folders
        record = tmp_path / "authority" / dm.RECORD_NAME
        own.setattr(dm, "record_path", lambda: record)
        for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
            (tmp_path / folder).mkdir()
            own.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
        (tmp_path / "inventory").mkdir()
        own.setattr(dm, "seal_roots", lambda: (tmp_path / "etc", config.paths().state))
        dm.forget_cache()
        dm.ensure_folder()
        with dm.record_lock():
            dm.write_record(dm.transition(None, dm.LEGACY_SPLIT))
        yield core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory",
                           tmp_path / "backups")
    finally:
        own.undo()
        dm.forget_cache()


def _proc(tmp_path: Path, pid: int, holds: Path) -> Path:
    root = tmp_path / "proc"
    (root / str(pid) / "fd").mkdir(parents=True)
    (root / str(pid) / "comm").write_text("stray-writer\n")
    (root / str(pid) / "fd" / "3").symlink_to(holds)
    return root


@posix_only
def test_a_holder_is_named_and_a_writer_is_refused_while_frozen(hub, tmp_path):
    held = hub.state / "reads.xml"
    held.write_text("<reads/>")
    units = Units(hostlayout.HUB_UNIT, hostlayout.BACKUP_TIMER)
    proc, seen = _proc(tmp_path, 4242, held.resolve()), []

    def stop(command):
        units.run(command)
        if command[1] == "stop" and not seen:       # the writer a timer fired during the freeze
            with pytest.raises(dm.DatastoreRefused) as refused:
                dm.guard_store("S10", held)
            seen.append(refused.value.mode)

    with dm.transition_lock() as lock, pytest.raises(freezer.FreezeRefused) as stopped:
        freezer.freeze(lock, hub, run=stop, is_active=units.active, proc_root=proc)
    assert stopped.value.code == "holder" and "4242 (stray-writer)" in stopped.value.message
    assert seen == [dm.MIGRATING] and dm.read_mode().mode == dm.LEGACY_SPLIT
    assert units.running == {hostlayout.HUB_UNIT, hostlayout.BACKUP_TIMER} and held.read_text() == "<reads/>"


@posix_only
def test_a_holder_that_is_a_service_is_refused_with_the_command_that_stops_it(hub, tmp_path):
    held = hub.inventory / "inventory.db"
    held.write_bytes(b"")
    proc = _proc(tmp_path, 4242, held.resolve())
    (proc / "4242" / "cgroup").write_text("0::/system.slice/spoolwarden-inventory-remote.service\n")
    with dm.transition_lock() as lock, pytest.raises(freezer.FreezeRefused) as stopped:
        freezer.freeze(lock, hub, run=Units().run, is_active=Units().active, proc_root=proc)
    assert stopped.value.code == "holder"
    assert "sudo systemctl stop spoolwarden-inventory-remote.service" in stopped.value.message


@posix_only
def test_the_snapshot_holds_every_source_and_tells_what_changed(hub, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    with closing(sqlite3.connect(hub.state / "s.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t(x)")
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
    (hub.backups / "klipper-follow-queue").write_text("add p1\n")
    (hub.backups / "old-archive").write_text("not imported")
    units, folder = Units(), tmp_path / "run"

    def dump(path, *, holder):
        assert holder.fd >= 0
        path.write_bytes(b"dump")

    with dm.transition_lock() as lock:
        frozen = freezer.freeze(lock, hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
        freezer.snapshot(frozen, hub, folder, dump=dump)
        frozen.release()
    copy = freezer.snapshot_source(folder)
    assert (copy.state / "a.xml").read_text() == "<a/>"
    with closing(sqlite3.connect(copy.state / "s.sqlite3")) as db:
        assert db.execute("SELECT x FROM t").fetchall() == [(1,)]
    assert (copy.backups / "klipper-follow-queue").exists() and not (copy.backups / "old-archive").exists()
    assert freezer.changed(folder, hub) == []
    (hub.state / "a.xml").write_text("<b/>")
    assert freezer.changed(folder, hub) == ["state/a.xml"]


@posix_only
def test_a_failed_dump_leaves_no_snapshot_folder(hub, tmp_path):
    units, folder = Units(), tmp_path / "run"

    def dump(path, *, holder):
        raise OSError("disk full")

    with dm.transition_lock() as lock:
        frozen = freezer.freeze(lock, hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
        with pytest.raises(OSError):
            freezer.snapshot(frozen, hub, folder, dump=dump)
        frozen.undo()
    assert not folder.exists() and dm.read_mode().mode == dm.LEGACY_SPLIT


@posix_only
def test_a_run_gives_the_import_the_copies_and_stays_migrating_when_the_import_fails(hub, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units, work = Units(hostlayout.HUB_UNIT), tmp_path / "work"

    def dump(path, *, holder):
        path.write_bytes(b"dump")

    with pytest.raises(RuntimeError), freezer.conversion(
            hub, work=work, siem_targets=("syslog",), dump=dump, run=units.run, is_active=units.active,
            proc_root=tmp_path / "none") as run:
        assert (run.hashes_complete, run.phase, run.siem_targets) == (True, "snapshot", ("syslog",))
        assert run.source.state == work / run.run_id / "state" and (run.source.state / "a.xml").exists()
        assert len(run.run_id) == 32 and run.run_id.isalnum()
        run.set_phase("import")
        raise RuntimeError("the import failed")
    assert dm.read_mode().mode == dm.MIGRATING and units.running == set()
    assert 'phase="import"' in freezer.run_file().read_text(encoding="utf-8")


@posix_only
def test_the_copy_keeps_times_links_and_interrupted_imports(hub, tmp_path):
    """Review findings 2 to 5: what the import reads from the live folders it reads from the copy."""
    (hub.state / "labels").mkdir()
    (hub.state / "labels" / "a.xml").write_text("<a/>")
    (hub.state / "elsewhere").symlink_to(tmp_path / "other-disk")
    with closing(sqlite3.connect(hub.state / "s.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t(x)")
    (hub.state / "s.sqlite3-wal").write_bytes(b"")         # left by a killed Hub
    stage = hub.inventory.parent / ".native-import-1"
    stage.mkdir()
    (stage / "report.pending.xml").write_text("<report/>")
    (stage / "inventory.db").write_bytes(b"half written")
    (stage / "other").write_text("not asked for")
    old = 1_600_000_000_000_000_000
    for path in (hub.state / "labels" / "a.xml", hub.state / "labels", hub.state / "s.sqlite3",
                 stage / "report.pending.xml"):
        os.utime(path, ns=(old, old))
    units, folder = Units(), tmp_path / "run"

    def dump(path, *, holder):
        path.write_bytes(b"dump")

    with dm.transition_lock() as lock:
        frozen = freezer.freeze(lock, hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
        freezer.snapshot(frozen, hub, folder, dump=dump)
        frozen.release()
    for name in ("state/labels/a.xml", "state/labels", "state/s.sqlite3", ".native-import-1/report.pending.xml"):
        assert (folder / name).stat().st_mtime_ns == old, name
    assert os.readlink(folder / "state" / "elsewhere") == str(tmp_path / "other-disk")
    assert (folder / ".native-import-1" / "inventory.db").read_bytes() == b"half written"
    assert not (folder / ".native-import-1" / "other").exists()
    assert freezer.changed(folder, hub) == []


class _Reached(Exception):
    """The dump got past its guards."""


class _Database:
    """A connection and its cursor, as far as the dump goes before it reads tables."""

    def __init__(self):
        # the target of the first epoch raise, the exported snapshot, the database's name
        self.answers = [("spoolwarden",), ("snapshot-1",), ("spoolwarden",)]

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, _query):
        pass

    def fetchone(self):
        return self.answers.pop(0)

    def rollback(self):
        pass

    def close(self):
        pass


@posix_only
def test_the_real_dump_is_admitted_for_the_holder_under_migrating(hub, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store.restore import pg_dump_restore

    def reached(*_args):
        raise _Reached

    monkeypatch.setattr(pg_dump_restore, "_psycopg", lambda: (None, None, None))
    monkeypatch.setattr(pg_dump_restore, "_build_conninfo_for_role", lambda role: ("", {}, role))
    monkeypatch.setattr(pg_dump_restore, "_connect", lambda *a, **k: _Database())
    monkeypatch.setattr(pg_dump_restore, "_query_dump_metadata", reached)
    with dm.transition_lock() as lock:
        dm.enter_migrating(lock)
        with pytest.raises(_Reached):
            pg_dump_restore.dump_to_file(tmp_path / "database.dump", holder=lock)
        with pytest.raises(dm.DatastoreRefused):
            pg_dump_restore.dump_to_file(tmp_path / "database.dump")


@posix_only
@pytest.mark.parametrize("during", ["stop", "copy"])
def test_a_lost_terminal_puts_the_hub_back(hub, tmp_path, during):
    units, work, sent = Units(hostlayout.HUB_UNIT), tmp_path / "work", []

    def signalled():
        if not sent:
            sent.append(during)
            os.kill(os.getpid(), signal.SIGHUP)

    def run(command):
        units.run(command)
        if during == "stop" and command[1] == "stop":
            assert f'units="{hostlayout.HUB_UNIT}"' in freezer.run_file().read_text(encoding="utf-8")
            signalled()

    def dump(path, *, holder):
        signalled()
        path.write_bytes(b"dump")

    before = signal.getsignal(signal.SIGHUP)
    with pytest.raises(freezer.Interrupted), freezer.conversion(
            hub, work=work, siem_targets=(), dump=dump, run=run, is_active=units.active, proc_root=tmp_path / "none"):
        pytest.fail("the run must not be handed to the import")
    assert sent and dm.read_mode().mode == dm.LEGACY_SPLIT and units.running == {hostlayout.HUB_UNIT}
    assert not freezer.run_file().exists() and not any(work.glob("*"))
    assert signal.getsignal(signal.SIGHUP) == before


@posix_only
def test_a_unit_that_does_not_start_leaves_the_others_started(hub, tmp_path):
    units = Units(hostlayout.HUB_UNIT, hostlayout.WEB_UNIT)

    def run(command):
        if command[1:] == ["start", hostlayout.HUB_UNIT]:
            raise TimeoutError("no answer")
        units.run(command)

    with dm.transition_lock() as lock:
        frozen = freezer.freeze(lock, hub, run=run, is_active=units.active, proc_root=tmp_path / "none")
        assert frozen.undo() == [hostlayout.HUB_UNIT]
    assert units.running == {hostlayout.WEB_UNIT} and dm.read_mode().mode == dm.LEGACY_SPLIT


@posix_only
def test_a_unit_left_down_does_not_block_the_next_run(hub, tmp_path):
    units, work = Units(hostlayout.HUB_UNIT), tmp_path / "work"

    def run(command):
        if command[1] == "stop":
            units.run(command)          # nothing starts again

    def dump(path, *, holder):
        raise OSError("disk full")

    with pytest.raises(freezer.FreezeRefused) as stopped, freezer.conversion(
            hub, work=work, siem_targets=(), dump=dump, run=run, is_active=units.active, proc_root=tmp_path / "none"):
        pytest.fail("the run must not be handed to the import")
    assert stopped.value.code == "restart" and hostlayout.HUB_UNIT in stopped.value.message
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and not freezer.run_file().exists() and not any(work.glob("*"))



@posix_only
def test_only_a_split_installation_is_converted(hub, tmp_path):
    with dm.record_lock():
        dm.write_record(dm.transition(None, dm.HOME))
    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(freezer.FreezeRefused) as stopped, freezer.conversion(
            hub, work=tmp_path / "work", siem_targets=(), run=units.run, is_active=units.active):
        pytest.fail("no run")
    assert stopped.value.code == "mode" and units.calls == [] and not freezer.run_file().exists()
