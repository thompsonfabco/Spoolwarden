"""T07-2: the archive, the start order and the bounded wait. AT07-2 (mid-archive) and AT07-3 (stale selector, a
component that never answers). Made-up folders and units; the database is a stand-in and activation writes the record."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import _dump, database  # noqa: F401 - database is a fixture
from test_w01_t06_7 import sources  # noqa: F401 - sources is a fixture

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import activation_archive as archive
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_recovery as recovery

UNITS = (hostlayout.WEB_UNIT, hostlayout.HUB_UNIT, hostlayout.BACKUP_TIMER)     # what runs before, in no order


class _Row:
    """A readiness row that does not answer."""
    text = "hub.api does not answer"      # what the row says
    fix = ""                              # no action of its own


def _activate(handover) -> None:
    """What the database commit leaves behind: the record says ENTERPRISE_PG with the run's cutover id."""
    with dm.record_lock():
        record = dm.transition(dm.read_mode().record, dm.ENTERPRISE_PG, database_name="spool",
                               system_identifier="1", cutover_id=handover.run.cutover_id, epoch=1)
        dm.write_record(record)


@pytest.fixture
def activated(hub, sources, database, tmp_path):
    units = Units(*UNITS)
    units.old_record = dm.record_path().read_bytes()     # the selector from before the conversion
    recovery.start(hub, accept=lambda report: True, work=tmp_path / "work", siem_targets=(), dump=_dump,
                   run=units.run, is_active=units.active, proc_root=tmp_path / "none", activate=_activate)
    units.calls.clear()
    return units


def _finish(hub, units, tmp_path, **more):
    return archive.finish(hub, run_units=units.run, is_active=units.active, archive=tmp_path / "archive",
                          **{"failing": lambda: [], **more})


def _archived(tmp_path, run_id_folder: Path, path: Path) -> Path:
    return run_id_folder / "files" / path.relative_to(path.anchor)


@posix_only
def test_every_source_ends_in_one_place_and_the_seals_stay(hub, sources, activated, tmp_path):
    cutover = freezer.load_run().cutover_id
    told = _finish(hub, activated, tmp_path)
    folder = tmp_path / "archive" / cutover
    for path, text in sources.items():
        assert not path.exists() and _archived(tmp_path, folder, path).read_text() == text, path
    assert dm.read_seal(hub.state / "events") == cutover and (folder / archive.JOURNAL).exists()
    with pytest.raises(dm.DatastoreRefused):
        dm.guard_store("S10", hub.state / "reads.xml")
    started = [unit for _verb, unit in activated.calls]
    assert started == [hostlayout.DATASTORE_CHECK_UNIT, hostlayout.HUB_UNIT, hostlayout.WEB_UNIT,
                       hostlayout.BACKUP_TIMER]
    assert not freezer.run_file().exists()
    records = folder / archive.RECORDS
    assert (records / freezer.DUMP).exists() and (records / freezer.MANIFEST).exists()
    assert _finish(hub, activated, tmp_path) == []      # nothing left to do


@posix_only
def test_an_interrupted_move_is_finished_with_one_verified_copy(hub, sources, activated, tmp_path, monkeypatch):
    real, calls = archive._copy, []

    def breaks(*args):
        calls.append(args)
        if len(calls) == 3:
            raise OSError("power lost")
        return real(*args)

    monkeypatch.setattr(archive, "_copy", breaks)
    cutover = freezer.load_run().cutover_id
    with pytest.raises(OSError):
        _finish(hub, activated, tmp_path)
    folder = tmp_path / "archive" / cutover
    for path, text in sources.items():
        there = path if path.exists() else _archived(tmp_path, folder, path)
        assert there.read_text() == text and not activated.running, path
    monkeypatch.setattr(archive, "_copy", real)
    _finish(hub, activated, tmp_path)
    assert all(_archived(tmp_path, folder, p).read_text() == t and not p.exists() for p, t in sources.items())


@posix_only
def test_a_hub_that_never_answers_is_reported_and_nothing_goes_back(hub, sources, activated, tmp_path):
    now = iter(range(0, 10_000, 100))
    with pytest.raises(freezer.FreezeRefused) as refused:
        _finish(hub, activated, tmp_path, failing=lambda: [_Row()], clock=lambda: next(now), sleep=lambda s: None)
    assert refused.value.code == "ready" and "datastore show" in refused.value.message
    assert dm.read_mode().mode == dm.ENTERPRISE_PG and freezer.run_file().exists()
    with dm.transition_lock():
        pass        # released
    assert _finish(hub, activated, tmp_path)        # and the next try finishes


@posix_only
def test_a_stale_record_does_not_reopen_a_sealed_store(hub, sources, activated, tmp_path):
    _finish(hub, activated, tmp_path)
    dm.record_path().write_bytes(activated.old_record)      # the old record restored by hand
    dm.forget_cache()
    dm.check_start()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    with pytest.raises(dm.DatastoreRefused):
        dm.guard_store("S10", hub.state / "reads.xml")


def test_the_archive_lies_outside_every_seal_root_and_backup_root():
    from spoolwarden import config

    for root in (*dm.seal_roots(), config.paths().backups, freezer.WORK):
        assert not archive.ARCHIVE.is_relative_to(root) and not Path(root).is_relative_to(archive.ARCHIVE), root


def _snapshot(tmp_path, content: str):
    """A snapshot of one file, and an archive that holds that file with `content`."""
    snapshot, kept = tmp_path / "work" / "run", tmp_path / "archive" / "cut"
    source = tmp_path / "live" / "reads.xml"
    (snapshot / "state").mkdir(parents=True)
    (snapshot / "state" / "reads.xml").write_text("<reads/>")
    (snapshot / freezer.DUMP).write_bytes(b"dump")
    (snapshot / archive.conversion_seals.JOURNAL).write_text("<seals/>")
    (snapshot / freezer.MANIFEST).write_text(
        f'<snapshot><entry name="state/reads.xml" source="{source}" kind="file"/></snapshot>')
    moved = kept / "files" / source.relative_to(source.anchor)
    moved.parent.mkdir(parents=True)
    moved.write_text(content)
    return snapshot, kept


@posix_only
def test_the_snapshot_goes_only_when_the_archive_holds_all_of_it(tmp_path):
    snapshot, kept = _snapshot(tmp_path, "<reads/>")
    assert "removed" in archive.drop_snapshot(snapshot, kept) and not snapshot.exists()
    assert (kept / archive.RECORDS / freezer.DUMP).read_bytes() == b"dump"
    assert "removed" in archive.drop_snapshot(snapshot, kept)       # a stop in between is finished


@posix_only
def test_a_file_that_differs_keeps_the_snapshot(tmp_path):
    snapshot, kept = _snapshot(tmp_path, "<reads>newer</reads>")
    told = archive.drop_snapshot(snapshot, kept)
    assert "state/reads.xml" in told and "sudo rm -rf" in told and snapshot.exists()


def test_only_a_finished_archive_past_its_date_is_removed(tmp_path):
    today = date(2026, 1, 1)
    past = today - timedelta(days=1)
    for name, until, finished in (("old", past, "yes"), ("new", today, "yes"), ("odd", None, "yes"), ("half", past, "")):
        (tmp_path / name).mkdir()
        (tmp_path / name / archive.JOURNAL).write_text(
            f'<archive retain_until="{until or ""}" finished="{finished}"/>')
    assert [p.name for p in archive.expire(tmp_path, today)] == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["half", "new", "odd"]
