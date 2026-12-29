"""T06-6: resume and abandon an interrupted conversion, and the boot check's part. Made-up folders and units; the
database is a stand-in that records what was asked of it."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_import, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_preflight, conversion_validate
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look


class Database:
    """The import's journal as far as recovery uses it, and the answer about the cutover row."""

    def __init__(self):
        self.answer = dm.DB_NO_ROW     # what the cutover probe says
        self.dropped: list[str] = []   # run ids whose rows were removed
        self.imported: list[str] = []  # run ids imported
        self.findings: list = []       # what validation finds
        self.chosen: list[tuple] = []  # (table, key, keep) recorded
        self.looked: list[str] = []    # run ids the independent look was asked for
        self.run = None                # the database's run row

    def probe(self, _database_xml):
        return self.answer, ""


@pytest.fixture
def database(hub, monkeypatch) -> Database:
    db = Database()

    @contextlib.contextmanager
    def connections():
        yield None, None

    monkeypatch.setattr(recovery, "_connections", connections)
    monkeypatch.setattr(conversion_import, "current_run", lambda owner: db.run)
    monkeypatch.setattr(conversion_import, "drop", lambda owner, helper, run_id: db.dropped.append(run_id))
    monkeypatch.setattr(conversion_import, "import_frozen",
                        lambda owner, helper, run: db.imported.append(run.run_id))
    monkeypatch.setattr(conversion_validate, "validate_frozen",
                        lambda owner, run: conversion_validate.Report(1, list(db.findings)))
    monkeypatch.setattr(import_look, "check_frozen", lambda owner, run, left_out_by=(): db.looked.append(run.run_id))
    monkeypatch.setattr(conversion_validate, "resolve", lambda owner, run_id, revision, table, key, keep:
                        db.chosen.append((table, key, keep)))
    monkeypatch.setattr(dm, "probe_database", db.probe)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: hub))
    monkeypatch.setattr(dm, "find_seals", lambda *a, **k: [])
    monkeypatch.setattr(recovery, "_record_seals", lambda owner, run_id, journal: None)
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
def test_abandon_keeps_newer_files_and_restores_missing_and_damaged_ones(hub, database, tmp_path):
    for name in ("newer.xml", "gone.xml", "damaged.xml"):
        (hub.state / name).write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    (hub.state / "newer.xml").write_text("<later/>")
    (hub.state / "gone.xml").unlink()
    (hub.state / "damaged.xml").write_text("<hal")
    (hub.state / "new.xml").write_text("<new/>")
    told = " ".join(recovery.abandon(run=units.run, is_active=units.active))
    assert [(hub.state / n).read_text() for n in ("newer.xml", "gone.xml", "damaged.xml", "new.xml")] == [
        "<later/>", "<a/>", "<a/>", "<new/>"]
    assert "missing or damaged: state/damaged.xml, state/gone.xml." in told and "state/newer.xml" in told
    assert "sudo rm -rf -- " in told and "secrets" in told          # the damaged file was kept aside
    assert database.dropped == [run.run_id] and dm.read_mode().mode == dm.LEGACY_SPLIT
    assert units.running == {hostlayout.HUB_UNIT} and not freezer.run_file().exists()
    assert (run.source.state / "newer.xml").read_text() == "<a/>"      # something differs: the copies stay


@posix_only
def test_abandon_removes_the_copy_a_killed_look_left(hub, database, tmp_path):
    """DB-READ-3 T07-2 point 16: the look's copy holds the snapshot's secrets; abandon removes it, even when the
    snapshot itself is kept."""
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    copy = import_look.leftover(run.source.state.parent)
    (copy / "state").mkdir(parents=True)
    (copy / "state" / "token").write_text("secret")
    (hub.state / "a.xml").write_text("<later/>")                          # the snapshot is kept
    told = " ".join(recovery.abandon(run=units.run, is_active=units.active))
    assert not copy.exists() and run.source.state.parent.exists() and str(copy) not in told


@posix_only
def test_an_emptied_file_is_restored_and_a_changed_mode_keeps_the_snapshot(hub, database, tmp_path):
    (hub.state / "token").write_text("secret")
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    (hub.state / "token").write_text("")
    (hub.state / "a.xml").chmod(0o640 if (hub.state / "a.xml").stat().st_mode & 0o777 != 0o640 else 0o600)
    (hub.state / "token.conversion-pending").write_text("half")
    told = " ".join(recovery.abandon(run=units.run, is_active=units.active))
    assert (hub.state / "token").read_text() == "secret" and not (hub.state / "token.conversion-pending").exists()
    assert "state/a.xml" in told and run.source.state.parent.exists()


@posix_only
def test_a_record_that_was_not_shown_is_asked_about_before_the_run_goes_on(hub, database, tmp_path, monkeypatch):
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    left = conversion_import.Imported(refused=[core.Refused("I01", "spool 7", "a second record with this key")])
    monkeypatch.setattr(conversion_import, "import_frozen", lambda owner, helper, run: left)
    again = dict(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(**again)
    assert refused.value.code == "left_out" and "spool 7" in refused.value.message
    asked: list = []
    recovery.resume(confirm=lambda lines: not asked.extend(lines), **again)
    recovery.resume(confirm=lambda lines: not asked.extend(lines), **again)
    assert asked == ["I01 spool 7: a second record with this key"]       # asked once, then remembered


@posix_only
def test_a_run_whose_drop_began_is_not_resumed(hub, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.run = conversion_import.Run(run.run_id, run.cutover_id, 5, {conversion_import.DROPPING: True})
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert refused.value.code == "dropping" and "--abandon" in refused.value.message


@posix_only
def test_abandon_after_a_kill_during_the_copy_leaves_the_sources_alone(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    folder = tmp_path / "work" / ("a" * 32)
    (folder / "state").mkdir(parents=True)
    (folder / "state" / "a.xml").write_text("<half")
    with dm.transition_lock() as lock:
        source = replace(freezer.snapshot_source(folder), siem_targets=())      # a real run always sets them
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
    told = " ".join(recovery.abandon(run=units.run, is_active=units.active))
    assert (hub.state / "a.xml").read_text() == "<written since/>" and database.dropped == [run.run_id]
    # the Hub has run: no source is touched, and the snapshot of one that differs stays (D485, D486)
    assert not freezer.run_file().exists() and run.source.state.parent.exists() and "no source was touched" in told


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
    changed = why == "a source changed"         # the newer file wins, and then the snapshot stays (D481, D486)
    assert (hub.state / "a.xml").read_text() == ("<outside/>" if changed else "<a/>")
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and not freezer.run_file().exists()
    assert run.source.state.parent.exists() == changed


@posix_only
def test_resume_leaves_recovery_and_imports_the_same_snapshot(hub, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.answer = dm.DB_NO_ANSWER
    dm.check_start()
    database.answer = dm.DB_NO_ROW
    recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert database.imported == database.looked == [run.run_id]
    assert dm.read_mode().mode == dm.MIGRATING and units.running == set()


@posix_only
def test_resume_refuses_a_changed_source_and_stays_frozen(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").write_text("<outside/>")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert refused.value.code == "changed" and "state/a.xml" in refused.value.message
    assert refused.value.says_next and "--abandon" in refused.value.message and "--resume" not in refused.value.message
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


@posix_only
def test_a_finding_stops_the_run_frozen_and_its_collision_can_be_resolved(hub, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    database.findings = [conversion_validate.Finding("S01", "ops.a", '["1"]', "missing"),
                         conversion_validate.Finding("S02", "ops.b", '["2"]', "collision", "s", "t")]
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    report = run.source.state.parent / recovery.REPORT
    assert refused.value.code == "validation" and str(report) in refused.value.message
    assert dm.read_mode().mode == dm.MIGRATING and len(json.loads(report.read_text())["findings"]) == 2
    with pytest.raises(freezer.FreezeRefused):
        recovery.resolve(report, "existing", [1])      # not a collision
    assert len(recovery.resolve(report, "existing")) == 1 and database.chosen == [("ops.b", '["2"]', "existing")]


@posix_only
def test_a_new_conversion_shows_the_report_and_stops_nothing_when_declined(hub, database, monkeypatch):
    report = conversion_preflight.Report(listed=("S01 a.xml: damaged",), notes=("not measured",))
    monkeypatch.setattr(conversion_preflight, "check", lambda source=None: report)
    shown, units = [], Units(hostlayout.HUB_UNIT)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.start(hub, accept=lambda r: shown.append(r) is not None, run=units.run, is_active=units.active)
    assert refused.value.code == "declined" and shown == [report] and units.calls == []
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and not freezer.run_file().exists()


@posix_only
@pytest.mark.parametrize("error", [OSError("No space left on device"), RuntimeError("server closed the connection"),
                                   freezer.Interrupted("SIGHUP")])
def test_any_failure_of_the_command_names_the_way_out(hub, database, tmp_path, monkeypatch, capsys, error):
    _interrupted(hub, tmp_path, Units(hostlayout.HUB_UNIT))

    def fail(**_kw):        # the command passes its question and its activation
        raise error

    monkeypatch.setattr(recovery, "resume", fail)
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    args = argparse.Namespace(resume=True, abandon=False, resolve=None, keep=None, row=None, yes=True)
    assert cmd_datastore._handle_migrate(args) == 1
    said = "".join(capsys.readouterr())
    assert str(error) in said and "--resume" in said and "--abandon" in said


@posix_only
def test_abandon_without_the_snapshot_gives_the_hub_back_and_restores_nothing(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    shutil.rmtree(run.source.state.parent)
    (hub.state / "a.xml").write_text("<later/>")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert refused.value.code == "snapshot_gone"
    dm.check_start()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    told = recovery.abandon(run=units.run, is_active=units.active)
    assert "could not be compared" in told[0] and (hub.state / "a.xml").read_text() == "<later/>"
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and units.running == {hostlayout.HUB_UNIT}
    assert not freezer.run_file().exists()


def _second_name(state, outside):
    """Plant a second name for a newer file. Answers what the refusal names and a file that must survive."""
    os.link(state / "a.xml", outside)
    return state / "a.xml", outside


def _linked_folder(state, outside):
    (state / "sub").rename(outside)
    (state / "sub").symlink_to(outside)
    return state / "sub", outside / "b.xml"


def _linked_journal(state, outside):
    outside.write_text("journal")
    (state / "j.db-journal").symlink_to(outside)
    return state / "j.db-journal", outside


@posix_only
@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("plant", [_second_name, _linked_folder, _linked_journal])
def test_an_abandon_says_to_move_a_file_away_only_while_the_hub_is_frozen(hub, database, tmp_path, plant, frozen):
    (hub.state / "a.xml").write_text("<a/>")
    (hub.state / "sub").mkdir()
    (hub.state / "sub" / "b.xml").write_text("<b/>")
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table t (x)")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    if not frozen:
        dm.check_start()                        # the boot check gives the old mode back: the Hub runs again
        assert dm.read_mode().mode == dm.LEGACY_SPLIT
    (hub.state / "a.xml").write_text("<newer/>")
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table u (x)")      # changed, so a frozen abandon judges it, sidecars and all
        made.commit()
    named, kept = plant(hub.state, tmp_path / "outside")
    held = plant in (_second_name, _linked_folder)      # the snapshot has a copy to put in its place
    before = kept.read_bytes()
    if plant is _linked_journal and not frozen:     # no sidecar is judged once the Hub has run: nothing to refuse
        told = recovery.abandon(run=units.run, is_active=units.active)
        assert kept.read_bytes() == before and named.is_symlink() and "The Hub has run since" in " ".join(told)
        return
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert kept.read_bytes() == before and (hub.state / "a.xml").read_text() == "<newer/>"
    assert "`sudo spoolwarden datastore migrate --abandon` again" in message
    if not frozen:
        assert "newer than the snapshot and is left alone: nothing needs to be moved" in message
        assert "If the cause cannot be corrected" not in message and "copy in its place" not in message
        assert "This abandon stopped no service." in message
        return
    assert "This abandon stopped no service." not in message and "are still stopped" in message
    if held:
        assert f"move {named} away first: --abandon then puts the snapshot's copy in its place" in message
    else:
        assert f"move {named} away and keep it: the snapshot holds no copy of it" in message
        assert "changes written only there stay in the moved file" in message and "copy in its place" not in message
    named.rename(tmp_path / "moved-away")
    recovery.abandon(run=units.run, is_active=units.active)     # the words followed
    assert not freezer.run_file().exists()


@posix_only
def test_a_source_not_checked_after_the_hub_has_run_is_left_without_a_move(hub, database, tmp_path, monkeypatch):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    dm.check_start()

    def fails(*_args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(recovery, "_unlike", fails)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    assert refused.value.code == "not_checked"
    assert "nothing needs to be moved" in refused.value.message
    assert "If the cause cannot be corrected" not in refused.value.message


@posix_only
def test_a_planted_link_is_refused_by_name_and_its_target_stays(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    outside = tmp_path / "outside"
    outside.write_text("root's own")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").unlink()
    (hub.state / "a.xml").symlink_to(outside)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    assert refused.value.code == "link" and "a.xml" in refused.value.message
    assert outside.read_text() == "root's own" and (hub.state / "a.xml").is_symlink()
    assert freezer.run_file().exists()


@posix_only
@pytest.mark.parametrize("failure", [OSError(5, "read error"), RuntimeError("unexpected")])
def test_a_source_that_cannot_be_checked_stays_and_the_abandon_can_be_repeated(hub, database, tmp_path, monkeypatch,
                                                                               failure):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").write_text("<newer/>")

    def fails(*_args):
        raise failure

    with monkeypatch.context() as patched:
        patched.setattr(recovery, "_private_copy", fails)
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
    assert refused.value.code == "not_checked" and "a.xml" in refused.value.message
    assert (hub.state / "a.xml").read_text() == "<newer/>" and (run.source.state / "a.xml").read_text() == "<a/>"
    assert freezer.run_file().exists()
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<newer/>" and not freezer.run_file().exists()


@posix_only
def test_a_read_error_while_comparing_names_the_file_and_moving_it_away_goes_through(hub, database, tmp_path,
                                                                                     monkeypatch):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    digest, unreadable = hashlib.file_digest, (hub.state / "a.xml").stat().st_ino    # that file, not its replacement

    def failing(handle, name):
        if os.fstat(handle.fileno()).st_ino == unreadable:
            raise OSError(5, "Input/output error")
        return digest(handle, name)

    monkeypatch.setattr(freezer.hashlib, "file_digest", failing)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    assert refused.value.code == "not_checked" and str(hub.state / "a.xml") in refused.value.message
    assert "puts the snapshot's copy in its place" in refused.value.message
    (hub.state / "a.xml").rename(tmp_path / "moved-away.xml")
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<a/>" and not freezer.run_file().exists()


@posix_only
@pytest.mark.parametrize("name,damaged", [
    ("encoding.xml", b'<?xml version="1.0" encoding="no-such"?><a/>'),
    pytest.param("deep.json", b"[" * 100_000, id="deep.json"),
    ("format.db", None),
])
def test_content_that_cannot_be_read_counts_as_damaged_and_is_put_back(tmp_path, name, damaged):
    path = tmp_path / name
    if damaged is None:     # a schema format number no SQLite reads
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE t (v)")
        raw = bytearray(path.read_bytes())
        raw[44:48] = (9).to_bytes(4, "big")
        damaged = bytes(raw)
    path.write_bytes(damaged)
    assert recovery._readable(path, name.endswith(".db")) is False


@posix_only
def test_a_refused_abandon_names_what_it_had_restored(hub, database, tmp_path):
    for name in ("a.xml", "z.xml"):
        (hub.state / name).write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    (hub.state / "a.xml").unlink()                          # restored first, in name order
    (hub.state / "z.xml").unlink()
    (hub.state / "z.xml").symlink_to(tmp_path / "outside")
    for _try in range(2):
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
        assert "state/a.xml" in refused.value.message
    (hub.state / "z.xml").unlink()
    assert "state/a.xml" in " ".join(recovery.abandon(run=units.run, is_active=units.active))


@posix_only
def test_after_the_mode_was_given_back_a_missing_source_is_listed_and_the_snapshot_kept(hub, database, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    dm.check_start()
    (hub.state / "a.xml").unlink()
    told = " ".join(recovery.abandon(run=units.run, is_active=units.active))
    assert "state/a.xml" in told and "sudo rm -rf -- " in told and not (hub.state / "a.xml").exists()
    assert (run.source.state / "a.xml").read_text() == "<a/>" and not freezer.run_file().exists()



@posix_only
def test_a_snapshot_of_a_real_tree_is_taken(tmp_path):
    """Nothing of the snapshot is replaced; only the database dump, which needs PostgreSQL, is a file written here."""
    from spoolwarden.enterprise.store import conversion_files, conversion_freeze
    from spoolwarden.import_adapters import core

    roots = [tmp_path / name for name in ("etc", "state", "web", "inventory")]
    for root in roots:
        root.mkdir()
    (roots[1] / "events").mkdir()
    (roots[1] / "events" / "log.xml").write_text("<events/>")
    (roots[1] / ("half" + conversion_files.PENDING_SUFFIX)).write_text("x")
    with closing(sqlite3.connect(roots[3] / "items.db")) as db:
        db.execute("CREATE TABLE item (id INTEGER)")
        db.commit()
    source = core.Source(*roots, tmp_path / "backups")
    folder = tmp_path / "snapshot"
    conversion_freeze.snapshot(conversion_freeze.Frozen(None, ()), source, folder,
                               dump=lambda target, holder: target.write_bytes(b"dump"))
    assert (folder / "state" / "events" / "log.xml").read_text() == "<events/>"
    assert (folder / "inventory" / "items.db").exists() and not list(folder.rglob("*" + conversion_files.PENDING_SUFFIX))
    assert conversion_freeze.changed(folder, source) == []


def test_the_walk_lists_files_and_leaves_pending_names(tmp_path):
    from spoolwarden.enterprise.store import conversion_files, conversion_freeze
    from spoolwarden.import_adapters import core

    roots = [tmp_path / name for name in ("etc", "state", "web", "inventory")]
    for root in roots:
        root.mkdir()
    (roots[1] / "reads.xml").write_text("<reads/>")
    (roots[1] / ("half" + conversion_files.PENDING_SUFFIX)).write_text("x")
    found = [name for name, _path, _info in conversion_freeze._walk(core.Source(*roots, tmp_path / "backups"))]
    assert found == ["state/reads.xml"]


def _manifest(folder, entries) -> None:
    """A manifest of (path, kind) pairs in `folder`."""
    rows = "".join(f'<entry name="state/{n}" source="{path}" kind="{kind}"/>' for n, (path, kind) in enumerate(entries))
    (folder / freezer.MANIFEST).write_text(f"<manifest>{rows}</manifest>", encoding="utf-8")


_COPY = "move {} away first: --abandon then puts the snapshot's copy in its place."  # the words that promise a file's copy
_KEEP = "move {} away and keep it: the snapshot holds no copy of it"  # the words that say there is none


def test_each_named_file_is_promised_a_copy_by_itself(tmp_path):
    held, new = str(tmp_path / "a"), str(tmp_path / "a: b (1) [2].xml")   # the new one starts like the held one
    other, log = str(tmp_path / "pipe"), str(tmp_path / "j.db-wal")
    _manifest(tmp_path, [(held, "file"), (other, "other"), (tmp_path / "j.db", "database")])
    message = recovery._way_on(tmp_path, True, [held, new, None, held, other, log])
    assert message.count(_COPY.format(held)) == 1 and message.count("copy in its place") == 1
    for path in (new, other, log):
        assert _KEEP.format(path) in message
    assert message.count("If the cause cannot be corrected") == 4


def test_no_file_is_named_when_none_is_known(tmp_path):
    _manifest(tmp_path, [(tmp_path / "a.xml", "file")])
    message = recovery._way_on(tmp_path, True, [None])
    assert "correct the cause" in message and " move " not in message and "copy" not in message


def test_an_unreadable_manifest_promises_no_copy(tmp_path):
    (tmp_path / freezer.MANIFEST).write_text("<manifest", encoding="utf-8")
    path = str(tmp_path / "a.xml")
    assert _KEEP.format(path) in recovery._way_on(tmp_path, True, [path])


@posix_only
def test_only_a_source_named_in_full_is_a_refused_path(tmp_path):
    state, folder = tmp_path / "state", tmp_path / "runs" / "one"
    live = core.Source(tmp_path / "etc", state, tmp_path / "web", tmp_path / "inventory" / "i", tmp_path / "backups")

    def named(filename, checked=None):
        return recovery._refused_path(live, folder, OSError(5, "x", filename), checked)

    assert named(str(state / "a.xml")) == str(state / "a.xml")
    for unknown in ("a.xml", str(folder / "state" / "a.xml"), str(folder.parent / "one-changed-1" / "a.xml"), "/proc/x"):
        assert named(unknown) is None
    assert named(None) is None and named(None, state / "a.xml") == str(state / "a.xml")


@posix_only
@pytest.mark.parametrize("fault", ["no_right", "read_error"])
def test_a_log_that_cannot_be_read_is_kept_and_no_copy_is_promised(hub, database, tmp_path, monkeypatch, fault):
    if fault == "no_right" and os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table t (x)")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table u (x)")
        made.commit()
    log = hub.state / "j.db-wal"
    log.write_bytes(b"not yet in the database")
    copy = recovery._private_copy

    def failing(live, path, target, stage):
        if path == log:
            raise OSError(5, "Input/output error", str(path))
        return copy(live, path, target, stage)

    if fault == "no_right":
        log.chmod(0)
    else:
        monkeypatch.setattr(recovery, "_private_copy", failing)
        # root would first look for an account to replay the journal as, which a test box need not have
        monkeypatch.setattr(recovery.conversion_replay, "_identity", lambda *_args: None)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert refused.value.code == "not_checked" and _KEEP.format(log) in message and "copy in its place" not in message
    database_there = (hub.state / "j.db").read_bytes()
    log.rename(tmp_path / "kept-log")               # the words followed
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "j.db").read_bytes() == database_there and not freezer.run_file().exists()


@posix_only
def test_a_name_with_colon_spaces_and_brackets_gets_its_copy_back(hub, database, tmp_path, monkeypatch):
    path = hub.state / "a: b (1) [2].xml"
    path.write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    path.write_text("<newer/>")
    copy = recovery._private_copy

    def failing(live, source, target, stage):
        if source == path:
            raise OSError(5, "Input/output error", str(source))
        return copy(live, source, target, stage)

    monkeypatch.setattr(recovery, "_private_copy", failing)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    assert _COPY.format(path) in refused.value.message
    path.rename(tmp_path / "moved-away")
    recovery.abandon(run=units.run, is_active=units.active)
    assert path.read_text() == "<a/>" and not freezer.run_file().exists()


@posix_only
def test_an_error_with_only_the_last_part_of_a_name_still_names_the_file(hub, database, tmp_path, monkeypatch):
    path = hub.state / "a.xml"
    path.write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    path.write_text("")                 # emptied: abandon puts the copy back, after moving this one aside
    unlink = recovery.safe_fs.unlink_at

    def failing(dfd, name):
        if name == path.name:
            raise OSError(5, "Input/output error", name)
        return unlink(dfd, name)

    with monkeypatch.context() as patched:
        patched.setattr(recovery.safe_fs, "unlink_at", failing)
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
    assert _COPY.format(path) in refused.value.message
    path.rename(tmp_path / "moved-away")
    recovery.abandon(run=units.run, is_active=units.active)
    assert path.read_text() == "<a/>" and not freezer.run_file().exists()


@posix_only
def test_a_status_error_names_the_whole_path(hub, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import conversion_files

    (hub.state / "a.xml").write_text("<a/>")
    status = os.stat

    def failing(name, *args, **kwargs):
        if name == "a.xml":
            raise OSError(5, "Input/output error", name)
        return status(name, *args, **kwargs)

    live = core.Source(hub.etc, hub.state, hub.web, hub.inventory, tmp_path / "backups")
    with monkeypatch.context() as patched:
        patched.setattr(conversion_files.safe_fs, "supported", lambda: True)    # it asks about the real os.stat
        patched.setattr(conversion_files.os, "stat", failing)
        with pytest.raises(OSError) as raised:
            conversion_files.stat_of(live, hub.state / "a.xml")
    assert raised.value.filename == str(hub.state / "a.xml")


@posix_only
def test_an_error_that_names_no_file_names_none_in_the_way_on(hub, database, tmp_path, monkeypatch):
    (hub.state / "a.xml").write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)

    def fails(*_args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(recovery, "_unlike", fails)
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert "the sources: No space left on device" in message and " move " not in message and "copy" not in message
    recovery.abandon(run=units.run, is_active=units.active)     # the cause corrected
    assert not freezer.run_file().exists()


@posix_only
def test_a_sidecar_that_is_no_file_is_to_be_kept(hub, database, tmp_path):
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table t (x)")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    with contextlib.closing(sqlite3.connect(hub.state / "j.db")) as made:
        made.execute("create table u (x)")
        made.commit()
    (hub.state / "j.db-wal").mkdir()
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert "is not a regular file. Move it away and keep it" in message and "Remove it" not in message
    assert _KEEP.format(hub.state / "j.db-wal") in message
    (hub.state / "j.db-wal").rename(tmp_path / "kept")
    recovery.abandon(run=units.run, is_active=units.active)
    assert not freezer.run_file().exists()


@posix_only
@pytest.mark.parametrize("filename", [10, b"/x/a.xml", None])
def test_a_name_that_is_a_number_bytes_or_missing_names_no_file(tmp_path, filename):
    live = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "i", tmp_path / "backups")
    if isinstance(filename, bytes):
        filename = os.fsencode(tmp_path / "state" / "a.xml")
    error = OSError(5, "x", filename)
    assert recovery._refused_path(live, tmp_path / "runs" / "one", error) is None
    assert recovery._refused_path(live, tmp_path / "runs" / "one", error, live.etc / "b") == str(live.etc / "b")


@posix_only
def test_a_path_object_and_the_first_of_two_names_are_the_refused_path(tmp_path):
    live = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "i", tmp_path / "backups")
    first, second = live.state / "a.xml", live.state / "b.xml"
    for error in (OSError(5, "x", first), OSError(5, "x", str(first), None, str(second))):
        assert recovery._refused_path(live, tmp_path / "runs" / "one", error) == str(first)


@posix_only
def test_a_folder_that_cannot_be_listed_is_shown_as_an_error(hub, database, tmp_path, monkeypatch):
    sub = hub.state / "sub"
    sub.mkdir()
    (sub / "c.xml").write_text("<c/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    scandir, listed = os.scandir, sub.stat().st_ino

    def failing(top="."):
        if isinstance(top, int) and os.fstat(top).st_ino == listed:
            raise OSError(5, "Input/output error", top)     # what Python raises: the descriptor's number as the name
        return scandir(top)

    with monkeypatch.context() as patched:
        patched.setattr(os, "scandir", failing)
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert refused.value.code == "not_checked" and "the sources: Input/output error" in message
    assert " move " not in message and "copy" not in message
    recovery.abandon(run=units.run, is_active=units.active)     # the cause corrected
    assert not freezer.run_file().exists()


@posix_only
def test_a_status_error_in_the_walk_names_the_whole_path(hub, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import conversion_files

    (hub.state / "sub").mkdir()
    (hub.state / "sub" / "a.xml").write_text("<a/>")
    status = os.stat

    def failing(name, *args, **kwargs):
        if name == "a.xml":
            raise OSError(5, "Input/output error", name)
        return status(name, *args, **kwargs)

    live = core.Source(hub.etc, hub.state, hub.web, hub.inventory, tmp_path / "backups")
    with monkeypatch.context() as patched:
        patched.setattr(conversion_files.safe_fs, "supported", lambda: True)    # it asks about the real os.stat
        patched.setattr(conversion_files.os, "stat", failing)
        with pytest.raises(OSError) as raised:
            list(conversion_files.walk(live, hub.state))
    assert raised.value.filename == str(hub.state / "sub" / "a.xml")


@posix_only
@pytest.mark.parametrize("stands", ["link", "nothing", "file"])
def test_a_source_folder_that_is_not_one_is_to_be_made_again(hub, database, tmp_path, stands):
    (hub.state / "a.xml").write_text("<a/>")
    (hub.state / "sub").mkdir()
    (hub.state / "sub" / "b.xml").write_text("<b/>")
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    kept = tmp_path / "kept"
    hub.state.rename(kept)
    if stands == "link":
        hub.state.symlink_to(kept)
    elif stands == "file":
        hub.state.write_text("x")
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert f"put a real folder at {hub.state}, " in message and "the snapshot holds its content" in message
    assert "holds no copy" not in message and f"move {hub.state} away" not in message
    if os.path.lexists(hub.state):                  # the words followed
        hub.state.rename(tmp_path / "moved-away")
    hub.state.mkdir()
    recovery.abandon(run=units.run, is_active=units.active)
    assert (hub.state / "a.xml").read_text() == "<a/>" and (hub.state / "sub" / "b.xml").read_text() == "<b/>"
    assert not freezer.run_file().exists()


@posix_only
@pytest.mark.parametrize("name", ["k.db", "k.xml"])
def test_a_copy_that_cannot_be_read_is_named_and_not_promised(hub, database, tmp_path, name):
    if os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    path = hub.state / name
    if name == "k.db":
        with contextlib.closing(sqlite3.connect(path)) as made:
            made.execute("create table t (x)")
    else:
        path.write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    copy = run.source.state / name
    sound = copy.read_bytes()
    path.write_bytes(b"damaged, not empty" * 100)
    copy.chmod(0)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert refused.value.code == "not_checked" and f"{path}: the snapshot's copy {copy} could not be read" in message
    assert " move " not in message and "in its place" not in message
    copy.chmod(0o600)                               # the cause corrected
    recovery.abandon(run=units.run, is_active=units.active)
    assert path.read_bytes() == sound and not freezer.run_file().exists()


@posix_only
def test_a_read_error_in_the_copy_to_be_restored_names_the_copy(hub, database, tmp_path, monkeypatch):
    path = hub.state / "a.xml"
    path.write_text("<a/>")
    units = Units(hostlayout.HUB_UNIT)
    run = _interrupted(hub, tmp_path, units)
    path.write_text("")                             # emptied: the copy is restored
    copy, digest = run.source.state / "a.xml", freezer._sha

    def failing(file):
        if file == copy:
            raise OSError(5, "Input/output error")  # a read names no file
        return digest(file)

    with monkeypatch.context() as patched:
        patched.setattr(freezer, "_sha", failing)
        with pytest.raises(freezer.FreezeRefused) as refused:
            recovery.abandon(run=units.run, is_active=units.active)
    message = refused.value.message
    assert f"Input/output error ({copy})" in message and " move " not in message
    recovery.abandon(run=units.run, is_active=units.active)
    assert path.read_text() == "<a/>" and not freezer.run_file().exists()
