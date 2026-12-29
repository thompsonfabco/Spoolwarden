"""An interrupted restore holds the Hub in RECOVERY_REQUIRED (T08-3, D617): a stop at each step, then the start of the
Hub, status, revalidate, update, removal, resume and abandon, on the same Hub and on a new machine."""
from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, modules, safe_fs, updates
from spoolwarden.cli import cmd_core, context
from spoolwarden.enterprise.store import datastore_rebind
from spoolwarden.enterprise.store.restore import bound_live, bound_run, command, files, marks, swap
from spoolwarden.enterprise.store.restore import journal as restore_journal
import test_w01_f48_abandon as machines
from test_w01_f48_host_files import CUTOVER
from test_w01_t08_3_pg import NEW_PAIR, _BREAKS, _fail_once, _open, _prior, _unchanged, hub  # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

_REASON = dm.RESTORE_INTERRUPTED    # the record's reason while a restore holds it
_ROOT = Path(__file__).resolve().parents[2]    # the repository, for the two shell scripts


def _lost() -> Exception:
    return restore_journal.Refused("stopped", "stand-in")


# where the restore stops; a raised error leaves what a killed process would, as nothing is undone from the mark on
_STOPS = {
    "at the first rename": lambda hub, patch: _fail_once(patch, swap, "swap", 1, _lost()),
    **_BREAKS,
    "after the first rename": lambda hub, patch: _fail_once(patch, swap, "_rename", 2, _lost()),
    "before the release": lambda hub, patch: _fail_once(patch, restore_journal, "release", 1, _lost()),
}
_BOUND = ("after the re-bind", "before the release")    # no abandon from here on


def _shell(script: str, start: str, end: str, then: str = "", answer: str = "") -> subprocess.CompletedProcess:
    """The block of `script` from `start` to the first line `end` after it, run with the record's folder and, as the
    installed program, a stand-in that answers what `restore_held_text` says here."""
    text = (_ROOT / "install" / script).read_text(encoding="utf-8")
    block = text[text.index(start):]
    block = block[:block.index(f"\n{end}\n") + len(end) + 2]
    folder = dm.record_path().parent / "stand-in-venv"    # where the stand-in program is
    (folder / "bin").mkdir(parents=True, exist_ok=True)
    program = folder / "bin" / "python"
    block = re.sub(r"\$\w+/bin/python", program.as_posix(), block)    # the installed program the block asks
    answer = answer or f"cat <<'WORDS'\n{dm.restore_held_text()}\nWORDS"
    program.write_text(f"#!/bin/sh\n{answer}\n", encoding="utf-8")
    program.chmod(0o755)
    code = ('set -eu\nAUTHORITY_DIR="$1"\ndie() { printf "error: %s\\n" "$*" >&2; exit 1; }\n'
            f"{block}\n{then}\necho went-on\n")
    try:
        return subprocess.run([shutil.which("bash"), "-c", code, "bash", str(dm.record_path().parent)],
                              capture_output=True, text=True, timeout=60, check=False)
    finally:
        shutil.rmtree(folder)


def _scripts() -> tuple[subprocess.CompletedProcess, ...]:
    return (_shell("uninstall.sh", "# An unfinished database restore holds", "    exit 1\nfi"),
            _shell("install.sh", "refuse_held_restore() {", "}", "refuse_held_restore"))


def _goes_on(where: str) -> set[str]:
    """The words that go on after a stop at `where`."""
    if where == "at the first rename":
        return {"abandon"}
    return {"resume"} if where in _BOUND + _NEW_BOUND else {"resume", "abandon"}


def _held(monkeypatch, capsys, where: str) -> None:
    """What every place says and does while the restore holds the record."""
    words = dm.restore_held_text()
    action = words.removeprefix(dm.REASONS[_REASON]).strip()
    named = set(re.findall(r"restore --(resume|abandon)", words))
    assert words.startswith(dm.REASONS[_REASON]) and named == _goes_on(where), words
    status, line = dm.check_start()      # the boot check, as after a restart
    assert status == 0 and words in line and dm.RECOVERY_REQUIRED in line, line
    state = dm.read_mode()
    assert (state.mode, state.reason, state.action) == (dm.RECOVERY_REQUIRED, _REASON, action)
    assert dm.health_fields()["action"] == action
    assert f"fix: {action}" in dm.show_lines(state)
    with pytest.raises(dm.DatastoreRefused) as start:    # the Hub opens no store
        dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")
    assert start.value.action == action
    with pytest.raises(dm.DatastoreRefused) as revalidate:
        dm.revalidate()
    assert revalidate.value.reason == _REASON and revalidate.value.action == action
    consistent, lines = dm.verify()
    assert not consistent and f"fix: {action}" in lines, lines
    with pytest.raises(dm.DatastoreRefused) as rebind:
        datastore_rebind.inspect()
    assert rebind.value.reason == _REASON
    with pytest.raises(modules.ModuleError, match="restore --"):
        modules.check_enterprise_disable({"modules": {}}, saved={"modules": {"enterprise": True}})
    assert updates.job_refusal("update") == words and updates.job_refusal("rollback", verified="0.8.0") == words
    assert updates._mode_unfit_text("99.0.0") == words
    with monkeypatch.context() as patch:
        patch.setattr(updates, "_require_root", lambda: True)
        patch.setattr(updates, "_installed", lambda: True)
        patch.setattr(updates, "default_fetcher", lambda *_a: pytest.fail("the release server was asked"))
        patch.setattr(context, "_is_root", lambda: True)
        patch.setattr(cmd_core, "_kept_release", lambda: pytest.fail("the removal went on"))
        capsys.readouterr()
        assert updates.update({}) == 1
        assert words in capsys.readouterr().err
        assert cmd_core.cmd_uninstall(False, yes=True) == 1
        said = " ".join("".join(capsys.readouterr()).split())
        assert set(re.findall(r"restore --(resume|abandon)", said)) == named, said
    for script in _scripts():
        assert script.returncode == 1 and "went-on" not in script.stdout and words in script.stderr, script.stderr
    assert dm.read_mode().reason == _REASON and restore_journal.load() is not None     # none of that moved it


def _stored() -> dm.Record:
    """The record without what only says when it was written."""
    return replace(dm.read_mode().record, changed_at="", release="")


def _stopped(hub, monkeypatch, where: str):
    """A restore with the host files that stopped at `where`; the record before it and the Hub before it."""
    path = hub.make()
    hub.change_since()
    record, before = _stored(), hub.state()
    _STOPS[where](hub, monkeypatch)
    rc, said = hub.restore(path, with_host_files=True)
    if not hub.epg.cluster.is_running():
        hub.epg.cluster.start()
    assert rc == 1 and restore_journal.load() is not None and ("restore --" in said or "does not answer" in said), said
    return record, before


@pytest.mark.parametrize("where", _STOPS)
def test_a_stopped_restore_is_held_and_a_resume_releases_it(hub, monkeypatch, capsys, where):
    record, _before = _stopped(hub, monkeypatch, where)
    _held(monkeypatch, capsys, where)
    if where == "at the first rename":    # the restore rules: nothing was renamed, so it is taken back, not resumed
        rc, said = hub.word(command.resume)
        assert rc == 1 and "restore --abandon" in said and dm.read_mode().reason == _REASON, said
        return
    rc, said = hub.word(command.resume)
    assert rc == 0 and restore_journal.load() is None, said
    now = dm.read_mode()
    assert now.ok and now.mode == dm.ENTERPRISE_PG and now.record.earlier_mode == ""
    assert now.record.epoch > record.epoch and now.record.database_name == hub.epg.dbname
    assert all(script.returncode == 0 for script in _scripts())


@pytest.mark.parametrize("where", [name for name in _STOPS if name not in _BOUND])
def test_an_abandon_puts_back_exactly_the_record_from_before(hub, monkeypatch, capsys, where):
    record, before = _stopped(hub, monkeypatch, where)
    _held(monkeypatch, capsys, where)
    rc, said = hub.word(command.abandon)
    assert rc == 0, said
    assert _stored() == record and dm.read_mode().ok
    _unchanged(hub, before)


@pytest.mark.parametrize("where", _BOUND)
def test_a_bound_restore_stays_held_after_a_refused_abandon(hub, monkeypatch, capsys, where):
    _stopped(hub, monkeypatch, where)
    rc, said = hub.word(command.abandon)
    assert rc == 1 and "--resume" in said, said
    _held(monkeypatch, capsys, where)


def test_a_stop_before_the_mark_leaves_the_untouched_hub(hub, monkeypatch):
    path = hub.make()
    hub.change_since()
    record, before = _stored(), hub.state()
    _fail_once(monkeypatch, restore_journal, "hold", 1, _lost())
    rc, said = hub.restore(path, with_host_files=True)
    assert rc == 1 and restore_journal.load() is not None, said
    assert _stored() == record and hub.pair() == NEW_PAIR
    _open(hub)
    assert hub.rows() == before.rows
    with pytest.raises(dm.DatastoreRefused):
        dm.revalidate()
    rc, said = hub.word(command.abandon)
    assert rc == 0, said
    assert _stored() == record
    _unchanged(hub, before)


def test_a_stop_after_the_release_leaves_the_finished_hub(hub, monkeypatch):
    path = hub.make()
    hub.change_since()
    before = hub.state()
    _fail_once(monkeypatch, bound_run, "_forget", 1, _lost())
    rc, said = hub.restore(path)
    assert rc == 1 and dm.read_mode().mode == dm.ENTERPRISE_PG, said
    rc, said = hub.word(command.resume)
    assert rc == 0 and dm.read_mode().ok and restore_journal.load() is None, said
    _open(hub)
    assert hub.rows(_prior(hub)) == before.rows


@pytest.mark.parametrize("damaged", [False, True], ids=["held", "held, journal damaged"])
def test_revalidate_refuses_while_the_journal_is_there(hub, monkeypatch, damaged):
    _stopped(hub, monkeypatch, "after the swap")
    if damaged:
        restore_journal.path().write_bytes(b"not a journal")
    for record in (dm.read_mode().record,     # and whatever reason the record gives
                   replace(dm.read_mode().record, reason="", earlier_mode="")):
        with dm.record_lock():
            dm.write_record(record)
        with pytest.raises(dm.DatastoreRefused) as refused:
            dm.revalidate()
        assert refused.value.reason == _REASON
    if damaged:
        rc, said = hub.word(command.abandon)     # the note is written again from the record and the databases
        assert rc == 0 and "written again" in said and restore_journal.load() is None, said


def test_a_held_record_is_never_a_leftover(hub, monkeypatch):
    _stopped(hub, monkeypatch, "after the swap")
    (hub.etc / "enterprise" / "database.xml").unlink()
    assert not dm.is_leftover_record(dm.read_mode().record)
    with pytest.raises(dm.DatastoreRefused) as refused:
        dm.clear_leftover()
    assert refused.value.reason == _REASON and dm.read_mode().record is not None


# ---------------------------------------------------------------- the new machine

_NEW_STOPS = {    # as `_STOPS`, on a new machine; the first record is written by the stand-in bind
    "at the first rename": lambda patch: _fail_once(patch, swap, "swap", 1, _lost()),
    "after the first rename": lambda patch: _fail_once(patch, swap, "_rename", 2, _lost()),
    "after the swap": lambda patch: _fail_once(patch, files, "apply", 1, _lost(), after=True),
    "before the first record": lambda patch: _fail_once(patch, files, "_bind_new", 1, _lost()),
    "after the first record": lambda patch: _fail_once(patch, bound_run, "_proven_bound", 1, _lost()),
    "before the release": lambda patch: _fail_once(patch, restore_journal, "release", 1, _lost()),
}
_NEW_BOUND = ("after the first record", "before the release")    # no abandon from here on


@pytest.fixture
def machine(epg, tmp_path, monkeypatch):
    """A new machine as `test_w01_f48_abandon` sets one up, with a real record in place of its stand-in."""
    read_mode, move = dm.read_mode, restore_journal._move    # both replaced by the stand-in install
    made = machines._clean_install(epg, tmp_path, monkeypatch, generation=1)
    monkeypatch.setattr(dm, "read_mode", read_mode)
    monkeypatch.setattr(restore_journal, "_move", move)
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.LEGACY_SPLIT, generation=1))
    (config.paths().etc / "enterprise").mkdir(exist_ok=True)
    (config.paths().etc / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")

    def bind(_connect, journal) -> None:
        current = dm.read_mode().record
        with dm.record_lock():
            dm.write_record(replace(dm.transition(current, dm.RECOVERY_REQUIRED, reason=_REASON,
                                                  earlier_mode=journal.start_mode, cutover_id=CUTOVER, epoch=1,
                                                  database_name=journal.live_db), generation=1))
        with contextlib.closing(made.raw("postgres", True)) as admin:
            marks.put(admin, journal.live_db, marks.Mark(journal.restore_id, marks.LIVE, marks.BOUND))

    monkeypatch.setattr(files, "_bind_new", bind)
    yield made
    machines._drop_databases(made.raw, *made.names)


def _stopped_new(made, monkeypatch, where: str) -> dm.Record:
    record = _stored()
    _NEW_STOPS[where](monkeypatch)
    with pytest.raises(restore_journal.Refused):
        made.start()
    return record


@pytest.mark.parametrize("where", _NEW_STOPS)
def test_a_new_machine_is_held_and_a_resume_releases_it(machine, monkeypatch, capsys, where):
    _stopped_new(machine, monkeypatch, where)
    _held(monkeypatch, capsys, where)
    rc, said = machines._say(command.resume)
    if where == "at the first rename":
        assert rc == 1 and "restore --abandon" in said and dm.read_mode().reason == _REASON, said
        return
    assert rc == 0 and restore_journal.load() is None, said
    now = dm.read_mode()
    assert now.ok and now.mode == dm.ENTERPRISE_PG and now.record.cutover_id == CUTOVER


@pytest.mark.parametrize("where", [name for name in _NEW_STOPS if name not in _NEW_BOUND])
def test_a_new_machine_abandon_puts_back_exactly_the_record_from_before(machine, monkeypatch, capsys, where):
    record = _stopped_new(machine, monkeypatch, where)
    _held(monkeypatch, capsys, where)
    rc, said = machines._say(command.abandon)
    assert rc == 0, said
    assert _stored() == record and dm.read_mode().mode == dm.LEGACY_SPLIT
    with contextlib.closing(machine.raw("postgres", True)) as admin:
        assert swap.database_names(admin) & set(machine.names) == {machine.names[0]}
    assert restore_journal.load() is None


def test_the_first_record_of_a_new_machine_is_written_held(hub):
    """The real bind, on a database that has its cutover row, under the record a new machine has."""
    record = dm.read_mode().record
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.LEGACY_SPLIT, generation=record.generation))
    live = hub.epg.dbname
    journal = restore_journal.Journal("a" * 64, record.cutover_id, dm.LEGACY_SPLIT, "", record.generation, live,
                                      f"{live}_restore", f"{live}_before_restore")
    restore_journal.hold(journal)
    for _again in range(2):    # a resume repeats it
        files._bind_new(hub.raw, journal)
        now = dm.read_mode()
        assert (now.mode, now.reason, now.record.earlier_mode) == (dm.RECOVERY_REQUIRED, _REASON, dm.LEGACY_SPLIT)
        assert (now.record.database_name, now.record.cutover_id) == (live, record.cutover_id.replace("-", ""))
        assert now.record.epoch > 0 and now.record.generation == record.generation
    restore_journal.release(dm.ENTERPRISE_PG)
    assert dm.read_mode().ok and dm.read_mode().mode == dm.ENTERPRISE_PG
