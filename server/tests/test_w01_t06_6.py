"""T06-6: resume and abandon an interrupted conversion, and the boot check's part. Made-up folders and units; the
database is a stand-in that records what was asked of it."""
from __future__ import annotations

import contextlib
import shutil

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_import, conversion_recovery as recovery
from spoolwarden.import_adapters import core


class Database:
    """The import's journal as far as recovery uses it, and the answer about the cutover row."""

    def __init__(self):
        self.answer = dm.DB_NO_ROW     # what the cutover probe says
        self.dropped: list[str] = []   # run ids whose rows were removed
        self.imported: list[str] = []  # run ids imported

    def probe(self, _database_xml):
        return self.answer, ""


@pytest.fixture
def database(hub, monkeypatch) -> Database:
    db = Database()

    @contextlib.contextmanager
    def connections():
        yield None, None

    monkeypatch.setattr(recovery, "_connections", connections)
    monkeypatch.setattr(conversion_import, "drop", lambda owner, helper, run_id: db.dropped.append(run_id))
    monkeypatch.setattr(conversion_import, "import_frozen",
                        lambda owner, helper, run: db.imported.append(run.run_id))
    monkeypatch.setattr(dm, "probe_database", db.probe)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: hub))
    monkeypatch.setattr(dm, "find_seals", lambda *a, **k: [])
    monkeypatch.setattr(freezer, "WORK", hub.etc.parent / "work")
    return db


def _dump(path, *, holder):
    path.write_bytes(b"dump")


def _interrupted(hub, tmp_path, units) -> freezer.Conversion:
    """A run that stopped in the import: MIGRATING, units stopped, a complete snapshot."""
    with pytest.raises(RuntimeError), freezer.conversion(
            hub, work=tmp_path / "work", siem_targets=("syslog",), dump=_dump, run=units.run, is_active=units.active,
            proc_root=tmp_path / "none"):
        raise RuntimeError("killed")
    return freezer.load_run()


def _gone(run) -> bool:
    return not run.source.state.parent.exists() and not freezer.run_file().exists()


@posix_only
def test_the_run_file_tells_a_later_process_everything(hub, database, tmp_path):
    run = _interrupted(hub, tmp_path, Units(hostlayout.HUB_UNIT))
    assert (run.earlier, run.hashes_complete, run.active, run.siem_targets) == (
        dm.LEGACY_SPLIT, True, (hostlayout.HUB_UNIT,), ("syslog",))


@posix_only
def test_abandon_restores_what_changed_and_starts_the_units_that_ran(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").write_text("<changed/>")
    (hub.state / "new.xml").write_text("<new/>")
    told = recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<a/>" and not (hub.state / "new.xml").exists()
    kept = sorted(p.name for p in (tmp_path / "work").glob("*-changed-*/state/*"))
    assert kept == ["a.xml", "new.xml"] and "state/a.xml" in told[0]
    assert database.dropped == [run.run_id] and dm.read_mode().mode == dm.LEGACY_SPLIT
    assert units.running == {hostlayout.HUB_UNIT} and _gone(run)


@posix_only
def test_abandon_after_a_kill_during_the_copy_leaves_the_sources_alone(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    folder = tmp_path / "work" / ("a" * 32)
    (folder / "state").mkdir(parents=True)
    (folder / "state" / "a.xml").write_text("<half")
    with dm.transition_lock() as lock:
        source = freezer.snapshot_source(folder)
        run = freezer.Conversion("a" * 32, "c" * 32, dm.LEGACY_SPLIT, source, active=(hostlayout.WEB_UNIT,))
        run.set_phase("freeze")
        dm.enter_migrating(lock)
    units = Units()
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<a/>" and dm.read_mode().mode == dm.LEGACY_SPLIT
    assert units.running == {hostlayout.WEB_UNIT} and _gone(run)


@posix_only
@pytest.mark.parametrize("answer,code", [(dm.DB_NO_ANSWER, "database"), (dm.DB_UNREADABLE, "database"),
                                         (dm.DB_ROW, "activated")])
def test_abandon_is_refused_when_the_cutover_cannot_be_ruled_out(hub, database, tmp_path, answer, code):
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.answer = answer
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    assert refused.value.code == code and dm.read_mode().mode == dm.MIGRATING and not database.dropped
    assert freezer.run_file().exists() and run.source.state.parent.exists() and units.running == set()


@posix_only
def test_the_boot_check_gives_the_earlier_mode_back_and_abandon_then_touches_no_source(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    assert dm.check_start()[0] == 0 and dm.read_mode().mode == dm.LEGACY_SPLIT
    (hub.state / "a.xml").write_text("<written since/>")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active)
    assert refused.value.code == "restored"
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<written since/>" and database.dropped == [run.run_id] and _gone(run)


@posix_only
@pytest.mark.parametrize("why", ["no answer", "a source changed"])
def test_the_boot_check_stays_frozen_when_it_cannot_be_sure(hub, database, tmp_path, why):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    if why == "no answer":
        database.answer = dm.DB_NO_ANSWER
    else:
        (hub.state / "a.xml").write_text("<outside/>")
    dm.check_start()
    state = dm.read_mode()
    assert (state.mode, state.reason) == (dm.RECOVERY_REQUIRED, "migration_interrupted")
    database.answer = dm.DB_NO_ROW
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<a/>" and dm.read_mode().mode == dm.LEGACY_SPLIT and _gone(run)


@posix_only
def test_resume_leaves_recovery_and_imports_the_same_snapshot(hub, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.answer = dm.DB_NO_ANSWER
    dm.check_start()
    database.answer = dm.DB_NO_ROW
    recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert database.imported == [run.run_id] and dm.read_mode().mode == dm.MIGRATING and units.running == set()


@posix_only
def test_resume_refuses_a_changed_source_and_stays_frozen(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").write_text("<outside/>")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert refused.value.code == "changed" and "state/a.xml" in refused.value.message
    assert dm.read_mode().mode == dm.MIGRATING and units.running == set() and not database.imported


@posix_only
def test_resume_takes_the_snapshot_again_when_it_was_never_complete(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    shutil.rmtree(run.source.state.parent)
    run.hashes_complete = False
    run.set_phase("freeze")
    recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none", dump=_dump)
    assert (run.source.state / "a.xml").read_text() == "<a/>" and freezer.load_run().hashes_complete
    assert database.imported == [run.run_id]
