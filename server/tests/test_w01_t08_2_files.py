"""What a database restore does outside the database (T08-2): the files, hostile archives, the seals, the new machine's
refusals and the kept database. The databases are stand-ins: nothing here reaches PostgreSQL."""
from __future__ import annotations

import contextlib
import hashlib
import os
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.sax.saxutils import quoteattr

import pytest

from spoolwarden import __version__, backup_io as bio, datastore_mode as dm, safe_fs
from spoolwarden.backup import policy
from spoolwarden.enterprise.store import activation_archive
from spoolwarden.enterprise.store.restore import bound_run
from spoolwarden.enterprise.store.restore import situation
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.import_adapters import core
from spoolwarden.plugins.print_management import service as print_management

pytestmark = pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")    # safe_fs needs folder descriptors

ETC, STATE, WEB, STATION = (name for name, _ in policy.roots())    # the archive's root names
DUMP = b"dump"                                             # the database part of every archive here
CUTOVER = "0f8fad5b-d9cb-469f-a165-70867728950e"           # the installation the archives are of


@pytest.fixture
def host(monkeypatch, tmp_path):
    """The four roots, the journal's folder and a work folder, all below tmp_path."""
    monkeypatch.setattr(restore_journal, "_move", lambda *a, **k: None)    # the record is a stand-in: nothing to hold
    folders = {name: tmp_path / "host" / name for name in (ETC, STATE, WEB, STATION)}
    for folder in folders.values():
        folder.mkdir(parents=True)
    authority, work = tmp_path / "authority", tmp_path / "work"
    authority.mkdir()
    work.mkdir()
    source = core.Source(folders[ETC], folders[STATE], folders[WEB], tmp_path / "inventory", tmp_path / "backups")
    monkeypatch.setattr(policy, "roots", lambda: list(folders.items()))
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    monkeypatch.setattr(restore_journal, "path", lambda: authority / "restore-journal.xml")
    return SimpleNamespace(roots=folders, own=authority / restore_files.FOLDER, work=work, tmp=tmp_path)


def _journal(phase: str = "swapped", start: str = CUTOVER) -> restore_journal.Journal:
    return restore_journal.Journal(hashlib.sha256(DUMP).hexdigest(), CUTOVER, dm.ENTERPRISE_PG, start, 2, "spool",
                                   "spool_restore", "spool_before_restore", phase)


def _manifest() -> SimpleNamespace:
    return SimpleNamespace(sha256=hashlib.sha256(DUMP).hexdigest())


def _archive(host, members: dict[tuple[str, str], bytes], *, lists: bool = True) -> None:
    def file_line(root: str, path: str, data: bytes) -> str:
        return (f'<file root={quoteattr(root)} path={quoteattr(path)} sha256="{hashlib.sha256(data).hexdigest()}" '
                f'size="{len(data)}" mode="0777" owner="nobody" group="nogroup"/>')

    held = "".join(file_line(root, path, data) for (root, path), data in members.items())
    named = f"<bootstrap-files/><kept-files>{held}</kept-files>" if lists else ""
    manifest = (f'<spoolwarden-backup format="{policy.FORMAT}" kit="{__version__}"><modules><module name="enterprise"/>'
                f'</modules><files>{held}</files>{named}<enterprise-db sha256="{hashlib.sha256(DUMP).hexdigest()}" '
                f'size="{len(DUMP)}"/></spoolwarden-backup>')
    with zipfile.ZipFile(host.work / restore_files.ARCHIVE, "w") as zf:
        zf.writestr("manifest.xml", manifest)
        zf.writestr("enterprise/spoolwarden.dump", DUMP)
        for (root, path), data in members.items():
            zf.writestr(f"files/{root}/{path}", data)


def test_apply_puts_the_files_back_and_undo_gives_the_old_ones(host):
    (host.roots[ETC] / "config.xml").write_bytes(b"old")
    _archive(host, {(ETC, "config.xml"): b"new", (STATE, "printers/p/printer-report-1.xml"): b"report"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"old"
    restore_files.apply(_journal())
    restore_files.apply(_journal())     # again after a stop: the prior version is not taken from the new file
    report = host.roots[STATE] / "printers/p/printer-report-1.xml"
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"new" and report.read_bytes() == b"report"
    assert (host.roots[ETC] / "config.xml").stat().st_mode & 0o7777 == 0o640    # the table's, not the archive's 0777
    restore_files.undo(_journal())
    restore_files.undo(_journal())
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"old" and not report.exists()
    assert not host.own.exists()


def test_finish_removes_the_copies_and_a_later_apply_does_nothing(host):
    _archive(host, {(WEB, "kit_token"): b"t"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    restore_files.finish(_journal("rebound"))
    restore_files.finish(_journal("rebound"))
    restore_files.apply(_journal("rebound"))
    assert not host.own.exists() and (host.roots[WEB] / "kit_token").read_bytes() == b"t"


def test_a_file_changed_during_the_restore_is_not_discarded(host):
    _archive(host, {(ETC, "config.xml"): b"new"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    live = host.roots[ETC] / "config.xml"
    live.write_bytes(b"other")
    restore_files.give_back(_journal())
    assert str(live) in "".join(restore_files.closing_lines(_journal(), abandoned=True))
    assert live.read_bytes() == b"other"


def test_apply_does_nothing_once_the_re_bind_began(host):
    _archive(host, {(ETC, "config.xml"): b"new"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    (host.roots[ETC] / "config.xml").write_bytes(b"the Hub's own since")    # a stop before `finish`: the state is there
    restore_files.apply(_journal("rebound"))
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"the Hub's own since" and host.own.exists()


@pytest.mark.parametrize("step, abandoned", [("apply", False), ("give_back", True)])
def test_a_file_removed_after_it_was_put_in_place_stays_removed(host, step, abandoned):
    live = host.roots[ETC] / "config.xml"
    live.write_bytes(b"old")
    _archive(host, {(ETC, "config.xml"): b"new"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    if abandoned:
        restore_files.give_back(_journal())
    live.unlink()
    getattr(restore_files, step)(_journal())
    assert not live.exists()
    assert str(live) in "".join(restore_files.closing_lines(_journal(), abandoned=abandoned))


def test_an_abandoned_new_machine_gets_its_archived_stores_back(host, monkeypatch):
    monkeypatch.setattr(dm, "seal_roots", lambda: tuple(host.roots.values()))
    monkeypatch.setattr(activation_archive, "ARCHIVE", host.tmp / "archive")
    events, token = host.roots[STATE] / "events", host.roots[ETC] / "github_token"
    (events / "sub").mkdir(parents=True)
    (events / "sub" / "log").write_bytes(b"own")
    token.write_bytes(b"token")
    events.chmod(0o750)
    token.chmod(0o640)
    _archive(host, {(ETC, "config.xml"): b"new"})
    restore_files.prepare(_journal("verified", ""), _manifest(), host.work)
    restore_files.apply(_journal(start=""))
    assert not events.exists() and not token.exists()
    restore_files.undo(_journal(start=""))
    restore_files.undo(_journal(start=""))
    assert (events / "sub" / "log").read_bytes() == b"own" and token.read_bytes() == b"token"
    assert events.stat().st_mode & 0o7777 == 0o750 and token.stat().st_mode & 0o7777 == 0o640
    assert not dm.find_seals() and not (host.roots[ETC] / "config.xml").exists()
    assert not (host.tmp / "archive" / CUTOVER).exists()


def test_a_file_in_a_sealed_place_is_left_out(host, monkeypatch):
    monkeypatch.setattr(dm, "seal_roots", lambda: tuple(host.roots.values()))
    (host.roots[STATE] / ("events" + dm.SEAL_SUFFIX)).write_text("id\n")
    _archive(host, {(STATE, "events/db-high.xml"): b"high", (STATE, "events/sub/log"): b"x"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    restore_files.apply(_journal())
    assert not (host.roots[STATE] / "events").exists()
    restore_files.undo(_journal())
    assert not host.own.exists()


def test_seals_locks_and_host_files_are_never_written(host):
    seal = host.roots[STATE] / ("events" + dm.SEAL_SUFFIX)
    seal.write_text("this run\n")
    _archive(host, {(STATE, "events" + dm.SEAL_SUFFIX): b"foreign\n", (ETC, "job.lock"): b"x",
                    (ETC, "enterprise/database.xml"): b"credentials", (ETC, "test-fault"): b"x"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    assert seal.read_text() == "this run\n"
    assert not any((host.roots[ETC] / name).exists() for name in ("job.lock", "enterprise/database.xml", "test-fault"))


@pytest.mark.parametrize("path", ["../outside", "a/../../outside", "/etc/outside", "a//b"])
def test_a_member_name_that_leaves_its_root_is_refused(host, path):
    _archive(host, {(ETC, path): b"x"})
    with pytest.raises(restore_journal.Refused):
        restore_files.prepare(_journal("verified"), _manifest(), host.work)
    assert not (host.roots[ETC].parent / "outside").exists() and not host.own.exists()


@pytest.mark.parametrize("rel, link", [("sub/file", "sub"), ("file", "file")])
def test_a_link_on_the_way_to_a_target_is_refused(host, rel, link):
    outside = host.tmp / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"kept")
    os.symlink(outside if link == "sub" else outside / "file", host.roots[STATE] / link)
    _archive(host, {(STATE, rel): b"x"})
    with pytest.raises(restore_journal.Refused):
        restore_files.prepare(_journal("verified"), _manifest(), host.work)
    assert (outside / "file").read_bytes() == b"kept"


@pytest.mark.parametrize("lists, sha", [(False, None), (True, "0" * 64)])
def test_an_archive_without_lists_or_of_another_dump_is_refused(host, lists, sha):
    _archive(host, {(ETC, "config.xml"): b"x"}, lists=lists)
    manifest = SimpleNamespace(sha256=sha) if sha else _manifest()
    with pytest.raises(restore_journal.Refused):
        restore_files.prepare(_journal("verified"), manifest, host.work)
    assert not (host.roots[ETC] / "config.xml").exists()


def test_a_file_restore_still_refuses_a_sealed_folder(host):
    (host.roots[STATE] / ("events" + dm.SEAL_SUFFIX)).write_text("id\n")    # D489
    with pytest.raises(dm.DatastoreRefused):
        bio._guard_restore_folder(host.roots[STATE])


@pytest.mark.parametrize("mode, cutover, of, code", [
    (dm.ENTERPRISE_PG, "", dm.ENTERPRISE_PG, "mode"), (dm.LEGACY_SPLIT, "c", dm.ENTERPRISE_PG, "mode"),
    (dm.LEGACY_SPLIT, "", dm.LEGACY_SPLIT, "archive")])
def test_the_new_machine_path_needs_a_new_installation_and_a_converted_archive(mode, cutover, of, code):
    state = SimpleNamespace(mode=mode, record=SimpleNamespace(cutover_id=cutover))
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files._admit_new(SimpleNamespace(mode=of, cutover_id=CUTOVER), state)
    assert refused.value.code == code


def test_a_cutover_id_that_is_not_a_uuid_names_no_folder():
    bad = restore_journal.Journal("s", "../../etc", dm.LEGACY_SPLIT, "", 1, "spool", "r", "k")
    with pytest.raises(restore_journal.Refused):
        restore_files._cutover(bad)


@pytest.mark.parametrize("answer", [False, None, "no"])
def test_the_kept_database_stays_without_a_confirmation(host, monkeypatch, answer):
    record = SimpleNamespace(mode=dm.ENTERPRISE_PG, database_name="spool")
    monkeypatch.setattr(dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(dm, "read_mode", lambda *a: SimpleNamespace(mode=record.mode, record=record))
    monkeypatch.setattr(restore_files.swap, "database_names", lambda admin: {"spool", "spool_before_restore"})
    dropped = []
    monkeypatch.setattr(restore_files.swap, "drop_kept", lambda admin, live: dropped.append(live))
    connect = lambda name, autocommit: SimpleNamespace(close=lambda: None)
    with pytest.raises(restore_journal.Refused):
        restore_files.drop_kept(connect, lambda name: answer)
    assert not dropped
    assert restore_files.drop_kept(connect, lambda name: True) == "spool_before_restore" and dropped == ["spool"]


def test_the_run_places_the_files_on_its_way_from_the_swap_to_the_re_bind(host, monkeypatch):
    (host.roots[ETC] / "config.xml").write_bytes(b"old")
    _archive(host, {(ETC, "config.xml"): b"new"})
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    swapped = restore_journal.completed(_journal())
    record = SimpleNamespace(mode=dm.ENTERPRISE_PG, database_name="spool", epoch=1,    # as the re-bind leaves it
                             cutover_id=CUTOVER)
    monkeypatch.setattr(dm, "read_mode", lambda *a: SimpleNamespace(record=record))
    monkeypatch.setattr(bound_run.swap, "database_names", lambda _admin: {"spool", "spool_before_restore"})
    bound: list[dict] = []    # the arguments of the re-bind, which marks the database in its own transaction
    monkeypatch.setattr(bound_run.datastore_rebind, "bind_above", lambda *a, **k: bound.append(k))
    monkeypatch.setattr(bound_run.swap, "open_database", lambda *a: None)
    monkeypatch.setattr(bound_run.marks, "is_bound", lambda *a: bool(bound))     # there are no databases to mark
    monkeypatch.setattr(bound_run.marks, "put", lambda *a: None)
    monkeypatch.setattr(situation, "row", lambda *a, **k: None)
    bound_run._forward(None, swapped)
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"new" and not host.own.exists()


def test_a_new_machine_database_left_closed_by_a_stop_is_opened_before_the_bind(host, monkeypatch):
    done = []
    monkeypatch.setattr(restore_files.swap, "open_database", lambda admin, name: done.append(name))
    monkeypatch.setattr(restore_files, "apply", lambda journal, **_k: None)
    monkeypatch.setattr(restore_files.marks, "is_bound", lambda *_a: False)    # there are no databases to mark
    monkeypatch.setattr(restore_files.marks, "put", lambda *_a: None)
    monkeypatch.setattr(restore_files.bound_run, "_proven_swapped", lambda *_a: None)
    monkeypatch.setattr(restore_files.bound_run, "_proven_bound", lambda *_a: None)
    monkeypatch.setattr(restore_files, "finish", lambda journal: None)
    monkeypatch.setattr(restore_files, "_bind_new", lambda connect, journal: done.append("bind " + journal.live_db))
    monkeypatch.setattr(restore_files.bound_live, "fence",
                        lambda connect, name, *, new_machine: done.append(f"fence {name} {new_machine}"))
    monkeypatch.setattr(print_management, "approve_restored", lambda: done.append("approve"))
    restore_files._forward_new(None, None, restore_journal.completed(_journal(start="")))
    # the same hold as on the same Hub, and only then this machine's approval of Print Management
    assert done == ["spool", "bind spool", "fence spool True", "approve"]


def _new_machine(host, monkeypatch, databases: set[str]) -> SimpleNamespace:
    """`restore_new` on stand-ins up to the swap; `done` gets the checks and the take-back in the order they run."""
    done = []
    state = SimpleNamespace(mode=dm.LEGACY_SPLIT, record=SimpleNamespace(mode=dm.LEGACY_SPLIT, cutover_id="", generation=1))
    monkeypatch.setattr(dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(dm, "read_mode", lambda *a: state)
    monkeypatch.setattr(restore_files, "_admit_new", lambda *a: None)
    monkeypatch.setattr(restore_files, "_ask_archive", lambda: None)    # the machine's stores are not asked here
    monkeypatch.setattr(restore_files.conninfo, "load_config", lambda: SimpleNamespace(dbname="spool"))
    monkeypatch.setattr(restore_files.bound_run, "_services_stopped", lambda: done.append("services"))
    monkeypatch.setattr(restore_files, "prepare", lambda *a: done.append("prepare"))
    monkeypatch.setattr(restore_files, "undo", lambda journal: done.append("undo"))
    monkeypatch.setattr(restore_files.swap, "database_names", lambda admin: databases)
    monkeypatch.setattr(restore_files.swap, "create_scratch", lambda *a: done.append("create"))
    monkeypatch.setattr(restore_files.marks, "put", lambda *a: None)
    monkeypatch.setattr(restore_files.swap, "lock_down_scratch", lambda *a: None)
    monkeypatch.setattr(restore_files.swap, "swap", lambda *a: done.append("swap"))
    monkeypatch.setattr(restore_files.swap, "abandon", lambda *a, **k: done.append("abandon"))
    monkeypatch.setattr(restore_files.restore_load, "load", lambda *a: None)
    monkeypatch.setattr(restore_files.restore_load, "_as_owner", lambda cur: done.append("owner"))
    monkeypatch.setattr(restore_files.target, "make_inert", lambda *a, **_k: SimpleNamespace(lines=lambda: []))
    monkeypatch.setattr(restore_files.db_verifier, "verify_audit_chain", lambda cur: done.append("audit"))
    monkeypatch.setattr(restore_files.rls_policies, "check_rls_gate", lambda conn: done.append("gate"))
    raised = []      # (live next number, gap) the reader counter was raised with
    monkeypatch.setattr(restore_files.bound_live, "raise_reader_counter",
                        lambda cur, live_next, gap: raised.append((live_next, gap)))
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = None      # the install's database is not bound
    manifest = SimpleNamespace(sha256="s", cutover_id=CUTOVER, mode=dm.ENTERPRISE_PG)
    run = lambda: restore_files.restore_new(lambda *a: connection, host.tmp / "dump", manifest, host.work)
    return SimpleNamespace(run=run, done=done, raised=raised)


def _stop(code: str):
    def refuse(*_args):
        raise restore_journal.Refused(code, "stopped here")

    return refuse


def test_a_new_machine_restore_never_drops_a_foreign_scratch_database(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool", "spool_restore"})
    with pytest.raises(restore_journal.Refused) as refused:
        new.run()
    assert refused.value.code == "databases" and new.done == ["services"] and restore_journal.load() is None


def test_a_new_machine_restore_writes_nothing_while_a_service_runs(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files.bound_run, "_services_stopped", _stop("services"))
    with pytest.raises(restore_journal.Refused) as refused:
        new.run()
    assert refused.value.code == "services" and new.done == [] and restore_journal.load() is None


def test_a_service_started_during_the_load_stops_a_new_machine_restore_before_the_swap(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})

    def stopped() -> None:
        if "create" in new.done:
            _stop("services")()

    monkeypatch.setattr(restore_files.bound_run, "_services_stopped", stopped)
    with pytest.raises(restore_journal.Refused) as refused:
        new.run()
    assert refused.value.code == "services" and "swap" not in new.done
    assert new.done[-2:] == ["abandon", "undo"] and restore_journal.load() is None


def test_a_new_machine_restore_skips_the_source_hubs_reader_numbers_and_says_what_came_back(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files, "_forward_new",
                        lambda *a: restore_files.bound_run._notes().read_text(encoding="utf-8").splitlines())
    assert new.run() == [restore_files.NEW_MACHINE_LINE] and new.raised == [(1, 1000)]


def test_a_new_machine_restore_checks_the_audit_chain_and_runs_the_gate_as_owner(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files.rls_policies, "check_rls_gate", _stop("gate"))
    with pytest.raises(restore_journal.Refused):
        new.run()
    assert new.done == ["services", "prepare", "create", "audit", "owner", "abandon", "undo"]


def test_a_new_machine_restore_with_a_broken_audit_chain_is_taken_back(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files.db_verifier, "verify_audit_chain", _stop("audit"))
    with pytest.raises(restore_journal.Refused):
        new.run()
    assert new.done == ["services", "prepare", "create", "abandon", "undo"]


def test_a_new_machine_resume_does_not_swap_while_a_service_runs(host, monkeypatch):
    monkeypatch.setattr(restore_files.bound_run, "_services_stopped", _stop("services"))
    monkeypatch.setattr(restore_files.swap, "swap", lambda *a: pytest.fail("swapped"))
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files._forward_new(None, None, restore_journal.completed(_journal("target-verified", "")))
    assert refused.value.code == "services"


def test_a_new_machine_restore_stopped_before_the_first_rename_is_not_resumed(host, monkeypatch):
    restore_journal.completed(_journal("target-verified", ""))
    monkeypatch.setattr(dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(dm, "read_mode", lambda *a: SimpleNamespace(mode=dm.ENTERPRISE_PG, record=None))
    monkeypatch.setattr(restore_files.swap, "database_names", lambda admin: {"spool", "spool_restore"})
    monkeypatch.setattr(restore_files, "_forward_new", lambda *a: pytest.fail("went on"))
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files.resume_new(lambda *a: MagicMock())
    assert refused.value.code == "stale" and restore_journal.load() is not None


def test_a_new_machine_restore_asks_about_the_activation_archive_before_the_swap(host, monkeypatch):
    ask = restore_files._ask_archive    # the real question; `_new_machine` replaces it
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files, "_ask_archive", ask)
    monkeypatch.setattr(restore_files.core.Source, "installed", classmethod(lambda cls: None))
    monkeypatch.setattr(restore_files.conversion_seals, "places", lambda _live: [])

    def refuse(*_args, **_kwargs):
        raise restore_files.conversion_freeze.FreezeRefused("activation_archive", "a bad link")

    monkeypatch.setattr(restore_files.activation_archive, "check_archivable", refuse)
    with pytest.raises(restore_journal.Refused) as refused:
        new.run()
    assert refused.value.code == "archive" and not {"create", "swap"} & set(new.done), new.done


def test_what_a_new_machine_switches_off_is_committed(host, monkeypatch):
    new = _new_machine(host, monkeypatch, {"spool"})
    monkeypatch.setattr(restore_files, "_forward_new", lambda *a: None)
    connection = restore_files.target    # the module whose `make_inert` is replaced
    monkeypatch.setattr(connection, "make_inert", lambda scratch, *a, new_machine=False: (
        new.done.append(("inert", new_machine, scratch.mock_calls[-1][0])), SimpleNamespace(lines=lambda: []))[1])
    new.run()
    # committed before: else the reading's transaction holds all that follows, and nothing of it is kept
    assert ("inert", True, "commit") in new.done


def test_the_owners_own_settings_file_comes_back_readable_by_the_service(host):
    _archive(host, {(ETC, "orders.csv"): b"a;b"})      # the archive says mode 0777, group nogroup
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    assert (host.roots[ETC] / "orders.csv").stat().st_mode & 0o7777 == 0o644    # never more than _ETC_MOST


@pytest.mark.parametrize("recorded, kept", [((restore_files.config.KIT_USER, 0o640), (restore_files.config.KIT_USER, 0o640)),
                                            (("nogroup", 0o6775), ("root", 0o644))])
def test_an_untabled_settings_file_keeps_group_and_mode_within_bounds(recorded, kept):
    perm = restore_files._as_it_was({"root": ETC, "path": "orders.csv", "group": recorded[0], "mode": str(recorded[1])})
    assert (perm.owner, perm.group, perm.mode) == ("root", *kept)


@pytest.mark.parametrize("name, locked", [("config.xml", True), ("config.json", True), ("cert.pem", False)])
def test_the_settings_are_written_under_their_save_lock(host, monkeypatch, name, locked):
    held = []      # the folders whose lock was taken, one per write

    @contextlib.contextmanager
    def editing(folder=None):
        held.append(folder)
        yield

    monkeypatch.setattr(restore_files.config, "editing", editing)
    (host.roots[ETC] / name).write_bytes(b"old")
    with restore_files._saving({"root": ETC, "path": name}, host.roots[ETC] / name):
        pass
    assert held == ([host.roots[ETC]] if locked else [])
    if name == "config.xml":
        held.clear()
        _archive(host, {(ETC, name): b"new"})
        restore_files.prepare(_journal("verified"), _manifest(), host.work)
        restore_files.apply(_journal())
        restore_files.undo(_journal())
        assert held == [host.roots[ETC]] * 2    # placed, then given back
