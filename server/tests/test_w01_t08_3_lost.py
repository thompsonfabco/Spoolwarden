"""An interrupted restore with a lost note (D667): each stop, times a missing, empty, damaged or foreign journal or
mode record, times both words in both orders with a boot between. Nothing bound is ever dropped, every case ends or is
held with words that are true."""
from __future__ import annotations

import contextlib
import re
import shutil
from dataclasses import replace

import pytest

from spoolwarden import datastore_mode as dm, safe_fs
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store.restore import bound_run, command, files, swap
from spoolwarden.enterprise.store.restore import journal as restore_journal
import test_w01_f48_abandon as machines
from test_w01_t08_3_hold_pg import (_NEW_STOPS, _ROOT, _STOPS, _fail_once, _lost, _shell, _stopped,  # noqa: F401
                                    _stopped_new, machine)
from test_w01_f48_host_files import CUTOVER
from test_w01_t08_3_pg import _open, hub    # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

_LATE = "after the release"    # released, but the restore's note is still there
_SAME = [*_STOPS, _LATE]    # every stop on the same Hub
_NOTES = ("journal", "record")    # which note is lost
_DAMAGE = ("missing", "empty", "damaged", "other")    # "other": a sound note of another restore
_ORDERS = {"resume first": ("resume", "abandon"), "abandon first": ("abandon", "resume")}    # both words, either way
_ELSEWHERE = "0f0f0f0f-1111-4222-8333-444444444444"    # an installation that is not this one
_FILE_MODES = (dm.HOME, dm.LEGACY_SPLIT)    # what a held boot never writes


def _lose(note: str, how: str) -> None:
    path = restore_journal.path() if note == "journal" else dm.record_path()
    if how == "missing":
        path.unlink(missing_ok=True)
    elif how == "empty":
        path.write_bytes(b"")
    elif how == "damaged":
        path.write_bytes(b"<not the note")
    elif note == "journal":
        sound = restore_journal.load()
        restore_journal.save(replace(sound, start_cutover_id=_ELSEWHERE, archive_cutover_id=_ELSEWHERE,
                                     start_epoch=sound.start_epoch + 7))
    else:
        dm.forget_cache()
        with dm.record_lock():
            dm.write_record(replace(dm.read_mode().record, cutover_id=_ELSEWHERE, epoch=41, reason="",
                                    earlier_mode="", mode=dm.ENTERPRISE_PG, system_identifier="1"))
    dm.forget_cache()


def _old_data_kept(hub, before) -> None:
    """The data from before the restore is the Hub's again (taken back) or in the kept database (completed)."""
    _open(hub)
    kept = f"{hub.epg.dbname}_before_restore"    # where a completed restore leaves it
    got = hub.rows(kept if kept in hub.databases() else None)
    old = {table: rows for table, rows in before.rows.items() if table != "sequences"}
    assert {table: got.get(table) for table in old} == old


def _seed_rows(made, monkeypatch) -> None:
    """The stand-in's loaded database gets the cutover row a real dump brings, and its bind raises the epoch."""
    with contextlib.closing(made.raw(made.names[1], True)) as conn:
        conn.execute("CREATE SCHEMA sw_meta")
        conn.execute("CREATE TABLE sw_meta.datastore_singleton (cutover_id uuid, generation int, epoch int)")
        conn.execute("INSERT INTO sw_meta.datastore_singleton VALUES (%s, 1, 0)", (CUTOVER,))
    bind = files._bind_new

    def raising(connect, journal) -> None:
        bind(connect, journal)
        with contextlib.closing(made.raw(made.names[0], True)) as conn:
            conn.execute("UPDATE sw_meta.datastore_singleton SET epoch = 1")

    monkeypatch.setattr(files, "_bind_new", raising)


def _boot() -> None:
    dm.forget_cache()
    dm.check_start()
    dm.forget_cache()


def _released() -> bool:
    dm.forget_cache()
    return not restore_journal.path().exists() and dm.read_mode().ok


def _named(text: str) -> set[str]:
    return set(re.findall(r"restore --(resume|abandon)", text))


def _finish(word) -> None:
    """Held or not: what the words name must go on, and the restore ends."""
    for _turn in range(3):
        if _released():
            return
        named = _named(dm.restore_held_text())
        assert named, f"held with no command out: {dm.restore_held_text()}"
        chosen = "resume" if "resume" in named else "abandon"
        rc, said = word(getattr(command, chosen))
        assert rc == 0, f"the words named {chosen}: {said}"
        _boot()
    assert _released(), dm.restore_held_text()


def _both_words(word, order: str, write_row, row_there) -> None:
    written = False    # a row was written after a release
    for name in _ORDERS[order]:
        _boot()
        if not _released():
            assert dm.read_mode().mode not in _FILE_MODES or dm.read_mode().record is None
        rc, said = word(getattr(command, name))
        dm.forget_cache()
        if rc != 0 and not _released():
            assert "Traceback" not in said and f"restore --{name} again" not in said, said
        if _released() and not written:
            write_row()
            written = True
    _boot()
    _finish(word)
    if written:
        assert row_there(), "a row written after the release is lost"


@pytest.mark.parametrize("order", _ORDERS)
@pytest.mark.parametrize("how", _DAMAGE)
@pytest.mark.parametrize("note", _NOTES)
@pytest.mark.parametrize("where", _SAME)
def test_the_same_hub_with_a_lost_note(hub, monkeypatch, where, note, how, order):
    if where == _LATE:
        path = hub.make()
        hub.change_since()
        before = hub.state()
        _fail_once(monkeypatch, bound_run, "_forget", 1, _lost())
        hub.restore(path, with_host_files=True)
    else:
        _record, before = _stopped(hub, monkeypatch, where)

    def write_row() -> None:
        _open(hub)
        hub.run("CREATE SCHEMA IF NOT EXISTS after_release")

    def row_there() -> bool:
        _open(hub)
        return bool(hub.read("SELECT 1 FROM pg_namespace WHERE nspname = 'after_release'"))

    late = where == _LATE
    if late:    # released already: the row comes before anything is lost
        write_row()
    _lose(note, how)
    _both_words(hub.word, order, write_row, row_there)
    if late:
        assert row_there(), "a row written after the release is lost"
    _old_data_kept(hub, before)


@pytest.mark.parametrize("order", _ORDERS)
@pytest.mark.parametrize("how", _DAMAGE)
@pytest.mark.parametrize("note", _NOTES)
@pytest.mark.parametrize("where", _NEW_STOPS)
def test_a_new_machine_with_a_lost_note(machine, monkeypatch, where, note, how, order):
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    _seed_rows(machine, monkeypatch)
    _stopped_new(machine, monkeypatch, where)
    live = machine.names[0]

    def write_row() -> None:
        with contextlib.closing(machine.raw(live, True)) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS after_release")

    def row_there() -> bool:
        with contextlib.closing(machine.raw(live, True)) as conn:
            return bool(conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'after_release'").fetchone())

    _lose(note, how)
    _both_words(machines._say, order, write_row, row_there)
    with contextlib.closing(machine.raw("postgres", True)) as admin:
        assert live in swap.database_names(admin)


@pytest.mark.parametrize("where", ["at the first rename", "after the swap", "before the release"])
def test_both_notes_lost_is_held_or_goes_on_and_drops_nothing_of_unknown_owner(hub, monkeypatch, where):
    _record, before = _stopped(hub, monkeypatch, where)
    databases = hub.databases()
    _lose("journal", "missing")
    _lose("record", "missing")
    _boot()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    assert _named(dm.restore_held_text()), dm.restore_held_text()
    assert hub.databases() == databases    # a boot and the words change nothing
    _finish(hub.word)
    _old_data_kept(hub, before)


@pytest.mark.parametrize("where", ["at the first rename", "after the first rename", "after the swap"])
def test_a_boot_with_only_the_databases_left_writes_no_file_mode(machine, monkeypatch, where):
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    _stopped_new(machine, monkeypatch, where)
    _lose("journal", "missing")
    _lose("record", "missing")
    shutil.rmtree(files._own_folder(), ignore_errors=True)    # nothing of the restore is left beside the record
    _boot()
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED, dm.show_lines(dm.read_mode())


@pytest.mark.parametrize("note", _NOTES)
def test_without_postgresql_the_hub_is_held_and_nothing_changes(hub, monkeypatch, note):
    _stopped(hub, monkeypatch, "after the swap")
    databases = hub.databases()
    _lose(note, "missing")
    with monkeypatch.context() as patch:
        def away(*_a, **_k):
            raise OSError("no answer")

        patch.setattr(command, "connect", away)
        _boot()
        assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
        assert "PostgreSQL does not answer" in dm.restore_held_text() and not _named(dm.restore_held_text())
        for word in (command.resume, command.abandon):
            rc, said = hub.word(word)
            assert rc == 1, said
    assert hub.databases() == databases
    _finish(hub.word)


@pytest.mark.parametrize("where", ["after the first rename", "after the swap", "after the re-bind"])
def test_a_lost_files_list_keeps_the_earlier_copies(hub, monkeypatch, where):
    _stopped(hub, monkeypatch, where)
    listing = [p for p in files._own_folder().iterdir() if p.name == "state.xml"]
    assert listing
    listing[0].write_bytes(b"<not the list")
    dm.forget_cache()
    _finish(hub.word)


@pytest.mark.parametrize("how", [{"disaster": True}, {"without_sealed_secrets": True}, {}],
                         ids=["disaster", "without secrets", "plain"])
def test_a_file_restore_on_a_held_hub_is_refused_with_the_held_words(hub, monkeypatch, how):
    path = hub.make()
    _stopped(hub, monkeypatch, "after the swap")
    databases = hub.databases()
    rc, said = hub.restore(path, **how)
    assert rc == 1 and hub.databases() == databases, said
    assert _named(said) == _named(dm.restore_held_text()), said


def test_the_installer_calls_its_refusal():
    lines = (_ROOT / "install" / "install.sh").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if re.fullmatch(r"\s*refuse_held_restore\s*", line)]


@pytest.mark.parametrize("script, start, end, then", [
    ("uninstall.sh", "# An unfinished database restore holds", "    exit 1\nfi", ""),
    ("install.sh", "refuse_held_restore() {", "}", "refuse_held_restore"),
], ids=["uninstall", "install"])
def test_a_script_whose_question_fails_beside_a_restore_note_goes_no_further(tmp_path, monkeypatch, script, start, end, then):
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / "datastore-mode.xml")
    (tmp_path / "authority").mkdir()
    (tmp_path / "authority" / "restore-journal.xml").write_bytes(b"<not the note")
    done = _shell(script, start, end, then, answer="exit 1")    # the installed program cannot say
    assert done.returncode == 1 and "went-on" not in done.stdout and "cannot be told" in done.stderr, done.stderr
