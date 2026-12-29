"""T07-2: the archive, the start order and the bounded wait. AT07-2 (mid-archive) and AT07-3 (stale selector, a
component that never answers). Made-up folders and units; the database is a stand-in and activation writes the record."""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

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


_FIND_SEALS = dm.find_seals      # the real scan, taken before any fixture replaces it


def _finish(hub, units, tmp_path, **more):
    return archive.finish(hub, run_units=units.run, archive=tmp_path / "archive",
                          **{"failing": lambda: [], "is_active": units.active, **more})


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
    started = [unit for verb, unit in activated.calls if verb != "stop"]
    assert started == [hostlayout.DATASTORE_CHECK_UNIT, hostlayout.HUB_UNIT, hostlayout.WEB_UNIT,
                       hostlayout.BACKUP_TIMER]
    assert not freezer.run_file().exists()
    records = folder / archive.RECORDS
    assert (records / freezer.DUMP).exists() and (records / freezer.MANIFEST).exists()
    assert "complete" in _finish(hub, activated, tmp_path)[0]       # nothing left to do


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
def test_a_second_move_after_a_finished_one_says_it_is_finished(hub, sources, activated, tmp_path):
    _finish(hub, activated, tmp_path)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.start(hub, accept=lambda report: True)
    assert refused.value.code == "finished" and "--abandon" not in refused.value.message


@posix_only
def test_a_stale_record_does_not_reopen_a_sealed_store(hub, sources, activated, tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "find_seals", _FIND_SEALS)      # `database` stubs the scan; the seals are what count here
    _finish(hub, activated, tmp_path)
    dm.record_path().write_bytes(activated.old_record)      # the old record restored by hand
    dm.forget_cache()
    dm.check_start()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    with pytest.raises(dm.DatastoreRefused):
        dm.guard_store("S10", hub.state / "reads.xml")


@posix_only
def test_a_file_with_two_names_is_archived(hub, sources, activated, tmp_path):
    path, text = next(iter(sources.items()))
    other = tmp_path / "second-name"
    os.link(path, other)
    cutover = freezer.load_run().cutover_id
    _finish(hub, activated, tmp_path)
    assert not path.exists() and other.read_text() == text
    assert _archived(tmp_path, tmp_path / "archive" / cutover, path).read_text() == text


@posix_only
def test_a_later_resume_leaves_what_the_hub_wrote_since(hub, sources, activated, tmp_path):
    with pytest.raises(freezer.FreezeRefused):
        _finish(hub, activated, tmp_path, failing=lambda: [_Row()], ready_seconds=0)
    scratch = hub.state / "events" / "new-since"
    scratch.parent.mkdir(exist_ok=True)
    scratch.write_text("the Hub's own")
    _finish(hub, activated, tmp_path)
    assert scratch.read_text() == "the Hub's own"


@pytest.mark.parametrize("code,body,said", [(503, b'{"reason": "listener_pending"}', "listener_pending"),
                                           (502, b"<html>", "502")])
def test_readiness_gives_the_reason_of_api_ready(monkeypatch, code, body, said):
    def answers(opener, url, *args, **kwargs):
        raise urllib.error.HTTPError(url, code, "no", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", answers)
    [row] = archive.not_ready(1)
    assert "/api/ready" in row.text and said in row.text


def test_an_error_body_cut_short_does_not_escape_the_probe(monkeypatch):
    """The Hub stops in the middle of a 503 body: the probe answers with the status and does not raise."""
    import http.client

    class Cut(io.BytesIO):
        def read(self, *a):
            raise http.client.IncompleteRead(b'{"rea', 20)

    def answers(opener, url, *args, **kwargs):
        raise urllib.error.HTTPError(url, 503, "no", {}, Cut())

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", answers)
    [row] = archive.not_ready(1)
    assert row.text.endswith("answered 503")


@posix_only
def test_a_database_copy_counts_when_its_original_is_archived(tmp_path):
    snapshot, kept = _snapshot(tmp_path, "the original")
    source = tmp_path / "live" / "reads.xml"
    digest = hashlib.sha256(b"the original").hexdigest()
    (snapshot / freezer.MANIFEST).write_text(
        f'<snapshot><entry name="state/reads.xml" source="{source}" kind="database" sha256="{digest}"/></snapshot>')
    assert archive.drop_snapshot(snapshot, kept)[0] and _copied(kept) == ALWAYS


@posix_only
def test_an_archived_file_is_never_replaced(tmp_path):
    target = tmp_path / "reads.xml"
    target.write_text("first")
    assert archive._free(target, hashlib.sha256(b"first").hexdigest()) == target
    assert archive._free(target, hashlib.sha256(b"second").hexdigest()).name == "reads.xml.later-1"


@posix_only
def test_too_little_room_is_refused_before_the_commit(hub, sources, tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(1, 1, 0))
    seals = tuple({"path": str(path)} for path in sources)
    with pytest.raises(freezer.FreezeRefused) as refused:
        archive.check_archivable(hub, seals, tmp_path / "no-snapshot", tmp_path / "archive")
    assert refused.value.code == "archive" and "nothing is activated" in refused.value.message


def test_a_removal_of_an_archive_that_was_stopped_is_finished(tmp_path):
    (tmp_path / "cut.removing").mkdir()
    (tmp_path / "cut.removing" / "database.dump").write_text("x")
    assert archive.expire(tmp_path, date(2026, 1, 1)) and not list(tmp_path.iterdir())


@posix_only
def test_a_name_with_no_room_left_is_archived_and_kept_apart(hub, sources, activated, tmp_path):
    name = "n" * 255
    long = hub.state / "events" / name      # written after the seal; the move takes it like any other
    long.write_text("long")
    cutover = freezer.load_run().cutover_id
    _finish(hub, activated, tmp_path)
    assert _archived(tmp_path, tmp_path / "archive" / cutover, long).read_text() == "long" and not long.exists()
    later = archive._later(name, 1)
    assert len(later.encode()) <= 255 and later != archive._later("n" * 254 + "m", 1)


@posix_only
def test_a_unit_that_does_not_stop_keeps_the_sources(hub, sources, activated, tmp_path):
    with pytest.raises(freezer.FreezeRefused) as refused:
        _finish(hub, activated, tmp_path, is_active=lambda unit: True)
    assert refused.value.code == "units" and all(path.exists() for path in sources)


@posix_only
def test_a_check_that_fails_is_asked_again(hub, sources, activated, tmp_path):
    answers = [OSError("away"), []]

    def look():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert _finish(hub, activated, tmp_path, failing=look, sleep=lambda s: None) and not answers


@posix_only
def test_the_listener_is_brought_up_from_the_database_and_must_answer(hub, sources, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT)     # on before the conversion
    recovery.start(hub, accept=lambda report: True, work=tmp_path / "work", siem_targets=(), dump=_dump,
                   run=units.run, is_active=units.active, proc_root=tmp_path / "none", activate=_activate)
    units.calls.clear()

    def silent():
        raise RuntimeError("the listener does not answer")

    with pytest.raises(freezer.FreezeRefused) as refused:
        _finish(hub, units, tmp_path, listener=silent, ready_seconds=0)
    assert hostlayout.MOONRAKER_INVENTORY_UNIT in refused.value.message
    assert ("start", hostlayout.MOONRAKER_INVENTORY_UNIT) not in units.calls      # never with the old setting
    assert _finish(hub, units, tmp_path, listener=lambda: units.running.add(hostlayout.MOONRAKER_INVENTORY_UNIT))


@posix_only
def test_a_lost_run_file_is_made_good_from_the_archive_journal(hub, sources, activated, tmp_path):
    run = freezer.load_run()
    archive.record_run(run, tmp_path / "archive")
    freezer.run_file().unlink()
    _finish(hub, activated, tmp_path)
    assert not any(path.exists() for path in sources) and hostlayout.HUB_UNIT in activated.running


@posix_only
def test_a_lost_run_file_without_a_journal_is_an_error(hub, sources, activated, tmp_path):
    freezer.run_file().unlink()
    with pytest.raises(freezer.FreezeRefused) as refused:
        _finish(hub, activated, tmp_path, work=tmp_path / "work")      # the snapshot is still there
    assert refused.value.code == "run_lost" and "modules apply" in refused.value.message


@posix_only
def test_a_healthy_converted_hub_without_journal_or_snapshot_has_nothing_left(hub, sources, activated, tmp_path):
    shutil.rmtree(freezer.load_run().source.state.parent)
    freezer.run_file().unlink()
    assert "complete" in _finish(hub, activated, tmp_path, work=tmp_path / "work")[0]


@posix_only
def test_the_archive_step_alone_runs_under_the_callers_lock_and_starts_nothing(hub, sources, activated, tmp_path):
    with dm.transition_lock() as lock:
        archive.archive_sources(lock, hub, run_units=activated.run, is_active=activated.active,
                                archive=tmp_path / "archive")
    assert not any(path.exists() for path in sources) and freezer.run_file().exists()
    assert {verb for verb, _unit in activated.calls} == {"stop"}
    assert _finish(hub, activated, tmp_path) and not freezer.run_file().exists()


@posix_only
def test_a_conversion_takes_the_lock_its_caller_holds(hub, sources, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    with dm.transition_lock() as lock:
        recovery.start(hub, accept=lambda report: True, work=tmp_path / "work", siem_targets=(), dump=_dump,
                       run=units.run, is_active=units.active, proc_root=tmp_path / "none", activate=_activate,
                       lock=lock)
    assert dm.read_mode().mode == dm.ENTERPRISE_PG


def test_abandon_removes_only_an_archive_folder_that_holds_nothing(tmp_path):
    for name, files in (("unused", [archive.JOURNAL]), ("used", [archive.JOURNAL, archive.FILES])):
        (tmp_path / name).mkdir()
        for file in files:
            (tmp_path / name / file).write_text("<archive/>")
        archive.forget(name, tmp_path)
    archive.forget("never-made", tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["used"]


def test_the_archive_lies_outside_every_seal_root_and_backup_root():
    from spoolwarden import config

    for root in (*dm.seal_roots(), config.paths().backups, freezer.WORK):
        assert not archive.ARCHIVE.is_relative_to(root) and not Path(root).is_relative_to(archive.ARCHIVE), root


def _snapshot(tmp_path, archived: str | None = None, live: str | None = None):
    """A snapshot of one file with a dump and lists; the file in the archive and in its own place as asked."""
    snapshot, kept = tmp_path / "work" / "run", tmp_path / "archive" / "cut"
    source = tmp_path / "live" / "reads.xml"
    (snapshot / "state").mkdir(parents=True)
    (snapshot / "state" / "reads.xml").write_text("<reads/>")
    (snapshot / freezer.DUMP).write_bytes(b"dump")
    (snapshot / archive.conversion_seals.JOURNAL).write_text("<seals/>")
    (snapshot / freezer.MANIFEST).write_text(
        f'<snapshot><entry name="state/reads.xml" source="{source}" kind="file"/></snapshot>')
    kept.mkdir(parents=True)
    for path, text in ((kept / "files" / source.relative_to(source.anchor), archived), (source, live)):
        if text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    return snapshot, kept


def _copied(kept: Path) -> set[str]:
    lines = (kept / archive.FILES).read_text(encoding="ascii").splitlines()
    return {entry["copy"] for entry in map(json.loads, lines) if "copy" in entry}


ALWAYS = {freezer.DUMP, freezer.MANIFEST, "seals.xml"}      # snapshot files that are nowhere else


@posix_only
@pytest.mark.parametrize("archived,live,extra", [
    ("<reads/>", None, set()),                          # identical in the archive
    (None, "<reads/>", set()),                          # identical in its own place
    ("<reads>newer</reads>", None, {"state/reads.xml"}),
    (None, "<reads>newer</reads>", {"state/reads.xml"}),
])
def test_only_what_is_nowhere_else_is_copied_before_the_snapshot_goes(tmp_path, archived, live, extra):
    snapshot, kept = _snapshot(tmp_path, archived, live)
    assert archive.drop_snapshot(snapshot, kept)[0] and not snapshot.exists()
    assert _copied(kept) == ALWAYS | extra
    records = kept / archive.RECORDS
    assert (records / freezer.DUMP).read_bytes() == b"dump"
    assert stat.S_IMODE((records / freezer.DUMP).stat().st_mode) == 0o400


@posix_only
def test_a_file_that_cannot_be_copied_keeps_the_snapshot_and_is_named(tmp_path, monkeypatch):
    snapshot, kept = _snapshot(tmp_path)
    real = archive._copy

    def fails(fd, path, target):
        if path.name == "reads.xml":
            raise OSError("unreadable")
        return real(fd, path, target)

    monkeypatch.setattr(archive, "_copy", fails)
    gone, told = archive.drop_snapshot(snapshot, kept)
    assert not gone
    assert "state/reads.xml" in told and "sudo rm -rf" in told and (snapshot / freezer.DUMP).exists()
    monkeypatch.setattr(archive, "_copy", real)
    assert archive.drop_snapshot(snapshot, kept)[0]       # the next --resume finishes


@posix_only
def test_a_removal_that_was_stopped_is_finished(tmp_path, monkeypatch):
    snapshot, kept = _snapshot(tmp_path)
    real = shutil.rmtree

    def stops(folder):
        (folder / freezer.MANIFEST).unlink()        # half removed
        raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "rmtree", stops)
    with pytest.raises(KeyboardInterrupt):
        archive.drop_snapshot(snapshot, kept)
    monkeypatch.setattr(shutil, "rmtree", real)
    assert archive.drop_snapshot(snapshot, kept)[0] and not snapshot.exists()
    assert (kept / archive.RECORDS / freezer.MANIFEST).exists()


def test_only_a_finished_archive_past_its_date_is_removed(tmp_path):
    today = date(2026, 1, 1)
    past = today - timedelta(days=1)
    for name, until, finished in (("old", past, "yes"), ("new", today, "yes"), ("odd", None, "yes"), ("half", past, "")):
        (tmp_path / name).mkdir()
        (tmp_path / name / archive.JOURNAL).write_text(
            f'<archive retain_until="{until or ""}" finished="{finished}"/>')
    assert [p.name for p in archive.expire(tmp_path, today)] == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["half", "new", "odd"]


# ---- the archive behind a link (D634) ----

def _close(folder):
    """`folder` and every folder above it closed to others, where this user's: a umask of 002 leaves them open."""
    for each in (folder, *folder.parents):
        info = each.stat()
        if info.st_uid == os.geteuid() and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            each.chmod(stat.S_IMODE(info.st_mode) & ~0o022)


def _linked(tmp_path, which):
    """An archive whose own folder, or whose parent folder, is a link: (the archive's path, the folder behind it)."""
    _close(tmp_path)
    disk, place = tmp_path / "disk", tmp_path / "var"
    for folder in (disk, place):
        folder.mkdir()
        folder.chmod(0o755)
    if which == "folder":
        link, held = place / "archive", disk
    else:
        link, held = place / "lib", disk / "archive"
    link.symlink_to(disk, target_is_directory=True)
    return (link if which == "folder" else link / "archive"), held


def _a_run(tmp_path):
    return SimpleNamespace(cutover_id="c1", run_id="r1", active=("a.service",),
                           source=SimpleNamespace(state=tmp_path / "snapshot" / "state"))


def _belongs_to_another(monkeypatch, link):
    """The link is another user's: given away where this process may, else said so by the look at it."""
    if os.geteuid() == 0:
        with contextlib.suppress(OSError):     # a user namespace with one user has no other to give it to
            os.lchown(link, 1000, 1000)
            return
    real = os.lstat

    def seen(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if os.fspath(path) != os.fspath(link):
            return info
        fields = list(info)
        fields[stat.ST_UID] = os.geteuid() + 1000
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", seen)


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
def test_an_archive_behind_roots_link_works_at_the_first_try(tmp_path, which):
    place, held = _linked(tmp_path, which)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    archive.check_archivable(None, (), snapshot, place)
    archive.record_run(_a_run(tmp_path), place)
    assert (held / "c1" / archive.JOURNAL).is_file()
    (held / "c1" / archive.JOURNAL).write_text('<archive retain_until="2000-01-01" finished="yes"/>')
    assert [p.name for p in archive.expire(place)] == ["c1"] and list(held.iterdir()) == []


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
def test_an_archive_behind_roots_link_takes_the_sealed_stores_at_the_first_try(hub, activated, tmp_path, which):
    for folder in ("disk", "var"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder).chmod(0o755)
    _close(tmp_path)
    link = tmp_path / "var" / ("archive" if which == "folder" else "lib")
    link.symlink_to(tmp_path / "disk", target_is_directory=True)
    place = link if which == "folder" else link / "archive"
    archive.finish(hub, run_units=activated.run, is_active=activated.active, failing=lambda: [], archive=place)
    assert list(place.glob(f"*/{archive.JOURNAL}"))


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
@pytest.mark.parametrize("fault", ["a link of another user", "a folder open to others"])
def test_an_archive_behind_a_link_others_can_change_is_refused_each_time(tmp_path, monkeypatch, which, fault):
    place, held = _linked(tmp_path, which)
    link = place if which == "folder" else place.parent
    if fault == "a link of another user":
        _belongs_to_another(monkeypatch, link)
    else:
        link.parent.chmod(0o777)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    steps = (lambda: archive.check_archivable(None, (), snapshot, place),
             lambda: archive.record_run(_a_run(tmp_path), place), lambda: archive.expire(place),
             lambda: archive.move_sources(None, _a_run(tmp_path), place))
    for step in steps * 2:
        with pytest.raises(freezer.FreezeRefused, match="a link on the way to the archive") as refused:
            step()
        assert refused.value.code == "link"
    assert list((tmp_path / "disk").iterdir()) == []      # nothing was made behind the link


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
def test_a_link_changed_after_the_check_is_looked_at_again(tmp_path, monkeypatch, which):
    place, held = _linked(tmp_path, which)
    link = place if which == "folder" else place.parent
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    archive.check_archivable(None, (), snapshot, place)
    other = tmp_path / "other"
    other.mkdir()
    link.unlink()
    link.symlink_to(other, target_is_directory=True)
    _belongs_to_another(monkeypatch, link)
    with pytest.raises(freezer.FreezeRefused, match="a link on the way to the archive"):
        archive.record_run(_a_run(tmp_path), place)
    assert list(other.iterdir()) == []


def _spoil(monkeypatch, folder, fault):
    """`folder` becomes another user's, or open to others."""
    if fault == "another user's":
        _belongs_to_another(monkeypatch, folder)
    else:
        folder.chmod(0o777)


def _held_folder(tmp_path, which):
    """A linked archive whose own folder exists: (the archive's path, the folder behind it)."""
    place, held = _linked(tmp_path, which)
    held.mkdir(mode=0o755, exist_ok=True)
    held.chmod(0o755)
    return place, held


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
@pytest.mark.parametrize("fault", ["another user's", "open to others"])
def test_a_linked_archive_others_can_change_is_refused_before_the_commit(tmp_path, monkeypatch, which, fault):
    place, held = _held_folder(tmp_path, which)
    _spoil(monkeypatch, held, fault)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    for step in (lambda: archive.check_archivable(None, (), snapshot, place),
                 lambda: archive.record_run(_a_run(tmp_path), place)) * 2:
        with pytest.raises(freezer.FreezeRefused, match="a link on the way to the archive"):
            step()
    assert list(held.iterdir()) == []      # nothing was made behind the link


@posix_only
@pytest.mark.parametrize("which", ["folder", "parent"])
@pytest.mark.parametrize("fault", ["another user's", "open to others"])
def test_a_linked_archive_spoiled_after_the_commit_stops_no_unit(hub, activated, tmp_path, monkeypatch, which, fault):
    place, held = _held_folder(tmp_path, which)
    archive.record_run(freezer.load_run(), place)
    _spoil(monkeypatch, held, fault)
    for _ in range(2):
        with pytest.raises(freezer.FreezeRefused, match="a link on the way to the archive"):
            archive.finish(hub, run_units=activated.run, is_active=activated.active, failing=lambda: [], archive=place)
    assert activated.calls == []


@posix_only
def test_a_folder_above_the_links_target_that_others_can_change_is_refused(tmp_path):
    _close(tmp_path)
    outer, place = tmp_path / "outer", tmp_path / "archive"
    for folder in (outer, outer / "held"):
        folder.mkdir()
        folder.chmod(0o755)
    outer.chmod(0o777)      # the target itself stays closed
    place.symlink_to(outer / "held", target_is_directory=True)
    with pytest.raises(freezer.FreezeRefused, match="a link on the way to the archive"):
        archive.record_run(_a_run(tmp_path), place)
    assert list((outer / "held").iterdir()) == []


def _give_away(monkeypatch, others: set, path):
    """`path` is another user's: given away where this process may, else said so by every look at it."""
    if os.geteuid() == 0:
        with contextlib.suppress(OSError):     # a user namespace with one user has no other to give it to
            os.lchown(path, 1000, 1000)
            return
    if not others:
        real = os.lstat

        def seen(name, *args, **kwargs):
            info = real(name, *args, **kwargs)
            if os.fspath(name) not in others:
                return info
            fields = list(info)
            fields[stat.ST_UID] = os.geteuid() + 1000
            return os.stat_result(fields)

        monkeypatch.setattr(os, "lstat", seen)
    others.add(os.fspath(path))


def _do_as_told(message: str, others: set) -> None:
    """Only what the refusal says to run, without root: a command it does not know fails the test."""
    [told] = re.findall("Run `([^`]*)`, then try again", message)
    for command in told.split(" && "):
        words = shlex.split(command)
        assert words[0] == "sudo", command
        match words[1:]:
            case ["chown", *flags, "root", path] if flags in ([], ["-h"]):
                if path in others:
                    others.remove(path)
                elif os.lstat(path).st_uid != os.geteuid():     # the tester's own counts as root's here
                    os.lchown(path, 0, 0)
            case ["chmod", "go-w", path]:
                os.chmod(path, stat.S_IMODE(os.stat(path).st_mode) & ~0o022)
            case ["rm", path]:
                os.unlink(path)
            case ["mv", "--backup=numbered", "-T", path, aside]:
                assert not os.path.lexists(aside)
                os.rename(path, aside)
            case ["install", "-d", "-m", "700", path]:
                mask = os.umask(0o022)      # the folders above are 0755, as install makes them
                try:
                    os.makedirs(path, exist_ok=True)
                finally:
                    os.umask(mask)
                os.chmod(path, 0o700)
            case _:
                pytest.fail(f"an unknown command: {command}")


def _folder(*folders):
    for folder in folders:
        folder.mkdir(exist_ok=True)
        folder.chmod(0o755)


def _bad(tmp_path, state, monkeypatch, others):
    """One thing wrong on the way to the archive: (the archive's path, what the refusal has to name, its mode)."""
    _close(tmp_path)
    disk, var = tmp_path / "disk", tmp_path / "var"
    _folder(disk, var)
    place = var / "archive"
    if state.startswith("plain "):      # no link on the way
        place.write_text("kept")
        place.chmod(0o600)
        return (place if state == "plain file" else place / "below"), place, 0o600
    if state in ("to a file", "parent to a file"):
        file = tmp_path / "file"
        file.write_text("kept")
        file.chmod(0o600)
        place.symlink_to(file)
        return (place if state == "to a file" else place / "archive"), file, 0o600
    if state == "last is a file":
        (disk / "archive").write_text("kept")
        (disk / "archive").chmod(0o600)
        (var / "lib").symlink_to(disk)
        return var / "lib" / "archive", disk / "archive", 0o600
    if state in ("to nothing", "parent to nothing"):
        place.symlink_to(tmp_path / "gone" / "disk")
        return (place if state == "to nothing" else place / "archive"), place, 0o777
    if state == "circle":
        place.symlink_to(var / "other")
        (var / "other").symlink_to(place)
        return place, place, 0o777
    if state in ("sticky entry", "above the target"):
        outer, held = tmp_path / "outer", tmp_path / "outer" / "mid" / "held"
        _folder(outer, outer / "mid", held)
        place.symlink_to(held)
        if state == "above the target":
            outer.chmod(0o777)
            return place, outer, 0o777
        outer.chmod(0o1777)
        _give_away(monkeypatch, others, outer / "mid")
        return place, outer / "mid", 0o755
    place.symlink_to(disk)
    named = {"link": place, "above the link": var, "last": disk}[state.partition(":")[0]]
    fault = state.partition(":")[2]
    if fault == "another's":
        _give_away(monkeypatch, others, named)
    else:
        named.chmod(int(fault, 8))
    return place, named, 0o777 if named == place else int(fault, 8) if fault != "another's" else 0o755


# the one thing wrong on the way, one case each
BAD = ("link:another's", "above the link:another's", "above the link:777", "last:another's", "last:775",
       "last:1777", "above the target", "sticky entry", "circle", "to nothing", "parent to nothing", "to a file",
       "parent to a file", "last is a file", "plain file", "plain file on the way")


@posix_only
@pytest.mark.parametrize("state", BAD)
def test_doing_only_what_the_refusal_says_lets_the_archive_through(tmp_path, monkeypatch, state):
    others: set = set()
    place, named, mode = _bad(tmp_path, state, monkeypatch, others)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    steps = (lambda: archive.check_archivable(None, (), snapshot, place),
             lambda: archive.record_run(_a_run(tmp_path), place), lambda: archive.expire(place),
             lambda: archive.move_sources(None, _a_run(tmp_path), place))
    for step in steps:
        with pytest.raises(freezer.FreezeRefused) as refused:
            step()
        assert f"{named} (owner uid " in refused.value.message and f"mode {mode:04o})" in refused.value.message
    _do_as_told(refused.value.message, others)
    archive.check_archivable(None, (), snapshot, place)
    archive.record_run(_a_run(tmp_path), place)
    assert archive.expire(place) == [] and (place / "c1" / archive.JOURNAL).is_file()


NO_FOLDER = ("the target is a file", "the last folder is a file", "the target is not there", "a file, no link")     # how the archive's folder stops being one


def _no_folder(place: Path, held: Path, state: str) -> None:
    """The archive's folder, or what its link names, stops being a folder."""
    if held.exists():
        shutil.rmtree(held)
    if state == "the target is not there":
        return
    held.write_text("kept")


@posix_only
@pytest.mark.parametrize("moment", ["before the question", "before the commit", "after the commit"])
@pytest.mark.parametrize("state", NO_FOLDER)
def test_no_folder_is_refused_in_words_at_each_moment(hub, activated, tmp_path, state, moment):
    _close(tmp_path)
    disk, var = tmp_path / "disk", tmp_path / "var"
    _folder(disk, var)
    place = var / "archive"
    held = disk / "archive" if state == "the last folder is a file" else disk
    if state == "a file, no link":
        held = place
    elif state == "the last folder is a file":
        (var / "lib").symlink_to(disk)
        place = var / "lib" / "archive"
    else:
        place.symlink_to(disk)
    run, snapshot = freezer.load_run(), tmp_path / "no-snapshot"
    steps = {"before the question": lambda: archive.check_archivable(None, (), snapshot, place),
             "before the commit": lambda: archive.record_run(run, place),
             "after the commit": lambda: archive.finish(hub, run_units=activated.run, is_active=activated.active,
                                                        failing=lambda: [], archive=place)}
    if moment != "before the question":
        archive.check_archivable(None, (), snapshot, place)
    if moment == "after the commit":
        archive.record_run(run, place)
    _no_folder(place, held, state)
    with pytest.raises(freezer.FreezeRefused) as refused:
        steps[moment]()
    assert ("not there" if state == "the target is not there" else "not a folder") in refused.value.message
    assert activated.calls == []
    _do_as_told(refused.value.message, set())
    steps[moment]()


@posix_only
@pytest.mark.parametrize("fault", ["another's", "open to others"])
def test_a_runs_own_folder_others_can_change_stops_no_unit(hub, activated, tmp_path, monkeypatch, fault):
    place, held = _held_folder(tmp_path, "folder")
    run, others = freezer.load_run(), set()
    archive.record_run(run, place)
    own = place / run.cutover_id        # the path as asked for; the look is at the folder behind the link
    behind = held / run.cutover_id
    if fault == "another's":
        _give_away(monkeypatch, others, behind)
    else:
        behind.chmod(0o777)
    finish = lambda: archive.finish(hub, run_units=activated.run, is_active=activated.active,  # noqa: E731
                                    failing=lambda: [], archive=place)
    written = (behind / archive.JOURNAL).read_bytes()
    other = replace(run, active=("other.service",))      # would show in the journal if it were written
    for step in (lambda: archive.record_run(other, place), lambda: archive.move_sources(hub, other, place), finish):
        with pytest.raises(freezer.FreezeRefused) as refused:
            step()
        assert f"{behind} (owner uid " in refused.value.message
    assert activated.calls == [] and own.is_dir() and (behind / archive.JOURNAL).read_bytes() == written
    _do_as_told(refused.value.message, others)
    finish()


def test_the_retention_timer_is_installed_and_enabled_whatever_the_modules_are():
    from spoolwarden import config
    apply_plan = importlib.import_module("spoolwarden.apply.plan")     # the package's `plan` is the function

    assert apply_plan._unit_files(hostlayout.ARCHIVE_EXPIRE_TIMER) == [
        hostlayout.ARCHIVE_EXPIRE_TIMER, hostlayout.ARCHIVE_EXPIRE_UNIT]
    units = Path(__file__).resolve().parents[2] / "install" / "systemd"
    service = (units / hostlayout.ARCHIVE_EXPIRE_UNIT).read_text(encoding="utf-8")
    acts = [(a.kind, a.arg) for a in apply_plan.plan(config.load())]
    for step in (("install_unit", hostlayout.ARCHIVE_EXPIRE_UNIT), ("install_unit", hostlayout.ARCHIVE_EXPIRE_TIMER),
                 ("enable", hostlayout.ARCHIVE_EXPIRE_TIMER)):
        assert step in acts, step
    assert f"-I -m {archive.__name__}\n" in service and f"ReadWritePaths=-{archive.ARCHIVE.as_posix()}\n" in service


def test_the_archive_step_refuses_a_lock_that_was_released():
    with pytest.raises(freezer.FreezeRefused) as refused:
        archive.archive_sources(dm.TransitionLock(-1))
    assert refused.value.code == "lock"
