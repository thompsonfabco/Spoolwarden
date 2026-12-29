"""Which database is which, marked by the restore itself (D739). The table of states: where the restore stopped (so the
mark of each of the three databases), which note is lost, a boot between or not, and the word that goes on. Each line is
a test, on a Hub that was on PostgreSQL and on a new machine, with real archives and the real bind."""
from __future__ import annotations

import contextlib
import socket
from dataclasses import replace

import pytest

from spoolwarden import config, datastore_mode as dm, safe_fs
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import activation_archive, conninfo
from spoolwarden.enterprise.store.restore import bound_run, command, files, marks, situation, swap, target
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.enterprise.store.restore import load as restore_load
from test_w01_t08_3_hold_pg import _fail_once, _lost
from test_w01_t08_3_pg import _open, hub    # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

_RESUME, _ABANDON = situation.RESUME, situation.ABANDON    # the two words


def _unmarked_scratch(patch) -> None:
    """Killed between making the scratch database and marking it: the second mark set is the scratch one's."""
    _fail_once(patch, marks, "put", 2, _lost())
    _fail_once(patch, swap, "abandon", 1, _lost())    # a killed process takes nothing back


def _while(module, name: str, patch) -> None:
    """Killed in `name`, before anything live changed."""
    _fail_once(patch, module, name, 1, _lost())
    _fail_once(patch, swap, "abandon", 1, _lost())


def _commit_without_record(patch) -> None:
    """A new machine stopped after the commit that marks the database bound and before its first record."""
    real = files._bind_new

    def bind(connect, journal) -> None:
        with pytest.MonkeyPatch.context() as inside:
            _fail_once(inside, dm, "write_record", 1, _lost())
            real(connect, journal)

    patch.setattr(files, "_bind_new", bind)


# stage -> (how the restore stops there, the marks of (live, scratch, kept), the words that go on with the restore's note,
# the words without it). "-": no such database; "U": unmarked.
_SAME = {
    "loading": (lambda p: _while(restore_load, "load", p), ("kept", "scratch new", "-"), {_ABANDON}, {_ABANDON}),
    "scratch unmarked": (_unmarked_scratch, ("kept", "U", "-"), {_ABANDON}, {_ABANDON}),
    "proven, not loaded yet": (lambda p: _while(target, "make_inert", p), ("kept", "scratch new", "-"),
                               {_ABANDON}, {_ABANDON}),
    "at the first rename": (lambda p: _fail_once(p, swap, "swap", 1, _lost()), ("kept", "scratch loaded", "-"),
                            {_ABANDON}, {_ABANDON}),
    "between the renames": (lambda p: _fail_once(p, swap, "_rename", 2, _lost()), ("-", "scratch loaded", "kept"),
                            {_RESUME, _ABANDON}, {_RESUME, _ABANDON}),
    "swapped": (lambda p: _fail_once(p, files, "apply", 1, _lost()), ("live loaded", "-", "kept"),
                {_RESUME, _ABANDON}, {_RESUME, _ABANDON}),
    "bound": (lambda p: _fail_once(p, bound_run.bound_live, "fence", 1, _lost()), ("live bound", "-", "kept"),
              {_RESUME}, {_RESUME}),
    "released": (lambda p: _fail_once(p, bound_run, "_forget", 1, _lost()), ("live done", "-", "kept"),
                 {_RESUME}, set()),
}
_NEW = {    # as `_SAME`, on a new machine; its kept database is the install's empty one
    "loading": (lambda p: _while(restore_load, "load", p), ("kept", "scratch new", "-"), {_ABANDON}, {_ABANDON}),
    "at the first rename": (lambda p: _fail_once(p, swap, "swap", 1, _lost()), ("kept", "scratch loaded", "-"),
                            {_ABANDON}, {_ABANDON}),
    "between the renames": (lambda p: _fail_once(p, swap, "_rename", 2, _lost()), ("-", "scratch loaded", "kept"),
                            {_RESUME, _ABANDON}, {_RESUME, _ABANDON}),
    "swapped": (lambda p: _fail_once(p, files, "_bind_new", 1, _lost()), ("live loaded", "-", "kept"),
                {_RESUME, _ABANDON}, {_RESUME, _ABANDON}),
    "bound, no record": (_commit_without_record, ("live bound", "-", "kept"), {_RESUME}, {_RESUME}),
    "bound": (lambda p: _fail_once(p, bound_run, "_proven_bound", 1, _lost()), ("live bound", "-", "kept"),
              {_RESUME}, {_RESUME}),
    "released": (lambda p: _fail_once(p, bound_run, "_forget", 1, _lost()), ("live done", "-", "kept"),
                 {_RESUME}, set()),
}
_NOTES = ("both kept", "journal lost", "record lost", "both lost")    # which of the two notes is gone


def _names(hub) -> tuple[str, str, str]:
    live = hub.epg.dbname
    return live, f"{live}_restore", f"{live}_before_restore"


def _marks_now(hub) -> tuple[str, ...]:
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        there, found = swap.database_names(admin), marks.read(admin)
    said = []
    for name in _names(hub):
        mark = found.get(name)
        said.append("-" if name not in there else "U" if mark is None
                    else mark.role if mark.role == marks.KEPT else f"{mark.role} {mark.state}")
    return tuple(said)


def _cutover_row(hub, name: str):
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        swap.open_database(admin, name)     # the kept one is closed
    with contextlib.closing(hub.raw(name, True)) as conn:
        return conn.execute("SELECT cutover_id::text, epoch FROM sw_meta.datastore_singleton").fetchone()


def _make_new_machine(hub) -> None:
    """The Hub becomes a fresh install set up for PostgreSQL: the schema with no row, a record without an installation."""
    with contextlib.closing(hub.raw(hub.epg.dbname, True)) as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("DELETE FROM sw_meta.datastore_singleton")
    dm.forget_cache()
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.LEGACY_SPLIT, generation=1))
    dm.forget_cache()


def _stop(hub, monkeypatch, table: dict, where: str, new_machine: bool):
    """A restore that stopped at `where`; the archive's row (installation, epoch) and the record from before."""
    path = hub.make()
    hub.change_since()
    archive = _cutover_row(hub, hub.epg.dbname)
    if new_machine:
        _make_new_machine(hub)
        monkeypatch.setattr(activation_archive, "ARCHIVE",      # where the fresh install's own stores are archived
                            config.paths().etc.parent / "activation-archive")
    dm.forget_cache()
    before = dm.read_mode().record
    with monkeypatch.context() as patch:
        table[where][0](patch)
        rc, said = hub.restore(path, with_host_files=not new_machine)
    assert rc == 1 and restore_journal.load() is not None, said
    assert _marks_now(hub) == table[where][1], said
    return archive, before


def _lose(notes: str) -> None:
    if notes in ("journal lost", "both lost"):
        restore_journal.path().unlink()
    if notes in ("record lost", "both lost"):
        dm.record_path().unlink()
    dm.forget_cache()


def _boot() -> None:
    dm.forget_cache()
    dm.check_start()
    dm.forget_cache()


def _turn(table: dict, where: str, notes: str) -> tuple[bool, str]:
    """For one line of the table: whether its word is run after the boot, and which word is tried first. Both alternate
    over the lines, so that every stop sees each."""
    number = list(table).index(where) + _NOTES.index(notes)
    return bool(number % 2), (_RESUME, _ABANDON)[number // 2 % 2]


def _decided(words: set[str]) -> None:
    decision = situation.decide_now()
    assert set(decision.words) == words, decision


def _check(hub, monkeypatch, table: dict, where: str, notes: str, new_machine: bool) -> None:
    archive, before = _stop(hub, monkeypatch, table, where, new_machine)
    _setup, at_stop, with_note, without = table[where]
    words = with_note if notes in ("both kept", "record lost") else without
    boot, word = _turn(table, where, notes)
    _lose(notes)
    _decided(words)     # no boot in between
    if boot:
        _boot()
        _decided(words)
        if where != "released" and notes in ("record lost", "both lost"):
            assert dm.read_mode().mode not in (dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG)    # held (D667)
    if word not in words:
        rc, said = hub.word(getattr(command, word))
        assert rc == 1 and _marks_now(hub) == at_stop, said
        if not words:    # released and the note gone: nothing is unfinished, and the kept database stays
            return
        word = next(iter(words))
    rc, said = hub.word(getattr(command, word))
    assert rc == 0, said
    dm.forget_cache()
    now = dm.read_mode()
    assert restore_journal.load() is None, said
    live, _scratch, kept = _names(hub)
    left = "U" if where == "scratch unmarked" else "-"    # a database without a mark stays (D739 (2))
    if word == _RESUME:
        assert _marks_now(hub) == ("live done", "-", "kept"), said
        assert now.ok and now.mode == dm.ENTERPRISE_PG, (now, said)
        row = _cutover_row(hub, live)
        assert now.record.epoch == row[1] > archive[1] and now.record.cutover_id.replace("-", "") \
            == row[0].replace("-", ""), (now.record, row, archive)
        if not new_machine:
            assert row[1] > _cutover_row(hub, kept)[1]
        assert situation.decide_now().none
        return
    assert _marks_now(hub) == ("U", left, "-"), said    # as before, and no mark left on the Hub's database
    if new_machine:
        assert now.mode == dm.LEGACY_SPLIT and not now.record.cutover_id, now
    else:
        assert now.ok and now.mode == dm.ENTERPRISE_PG and _cutover_row(hub, live) == archive, (now, before, said)


@pytest.mark.parametrize("notes", _NOTES)
@pytest.mark.parametrize("where", _SAME)
def test_the_table_on_the_same_hub(hub, monkeypatch, where, notes):
    _check(hub, monkeypatch, _SAME, where, notes, new_machine=False)


@pytest.mark.parametrize("notes", _NOTES)
@pytest.mark.parametrize("where", _NEW)
def test_the_table_on_a_new_machine(hub, monkeypatch, where, notes):
    _check(hub, monkeypatch, _NEW, where, notes, new_machine=True)


# ---------------------------------------------------------------- the rules beside the table

def test_a_kept_row_ahead_of_the_record_is_bound_above(hub, monkeypatch):
    path = hub.make()
    with contextlib.closing(hub.raw(hub.epg.dbname, True)) as conn:
        for _ in range(3):
            conn.execute("SELECT sw_meta.raise_datastore_epoch()")
    ahead = _cutover_row(hub, hub.epg.dbname)[1]
    assert ahead > dm.read_mode().record.epoch
    with monkeypatch.context() as patch:
        _SAME["swapped"][0](patch)
        hub.restore(path)
    restore_journal.path().unlink()
    assert hub.word(command.resume)[0] == 0
    assert _cutover_row(hub, hub.epg.dbname)[1] > ahead


def test_a_foreign_scratch_database_is_no_restore_and_is_not_dropped(hub):
    live, scratch, kept = _names(hub)
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        admin.execute(f'CREATE DATABASE "{scratch}"')
    try:
        dm.record_path().unlink()
        dm.forget_cache()
        assert situation.database_trace() == "" and situation.decide_now().none
        rc, said = hub.word(command.abandon)
        assert rc == 1 and "no restore is unfinished" in said and scratch in hub.databases(), said
    finally:
        with contextlib.closing(hub.raw("postgres", True)) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{scratch}"')


def test_a_finished_restore_is_not_resumed_again(hub):
    path = hub.make()
    assert hub.restore(path)[0] == 0
    dm.forget_cache()
    with dm.record_lock():
        dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="stale_dataset"))
    epoch = _cutover_row(hub, hub.epg.dbname)[1]
    rc, said = hub.word(command.resume)
    assert rc == 1 and "no restore is unfinished" in said, said
    assert dm.restore_held_text() == "" and _cutover_row(hub, hub.epg.dbname)[1] == epoch


def test_a_database_no_finished_restore_kept_is_not_dropped(hub):
    live, _scratch, kept = _names(hub)
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        admin.execute(f'CREATE DATABASE "{kept}"')
    try:
        with contextlib.closing(command.connect("postgres", True)) as admin:
            with pytest.raises(restore_journal.Refused, match="not marked as kept"):
                swap.drop_kept(admin, live)
        assert kept in hub.databases()
        rc, said = hub.restore(hub.make())
        assert rc == 1 and "no restore kept" in said, said
    finally:
        with contextlib.closing(hub.raw("postgres", True)) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{kept}"')


def test_the_word_of_the_boot_is_taken_after_the_hub_has_raised_its_epoch(hub, monkeypatch):
    def killed(patch) -> None:    # just after the restore's first note, before it marks anything
        _fail_once(patch, restore_journal, "save", 1, _lost(), after=True)

    first = {"first note": (killed, ("U", "-", "-"), {_RESUME}, {_RESUME})}
    _stop(hub, monkeypatch, first, "first note", new_machine=False)
    _boot()
    _decided({_RESUME})    # what the boot log names
    with contextlib.closing(hub.raw(hub.epg.dbname, True)) as conn:    # the Hub starts: nothing holds it
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE sw_meta.datastore_singleton SET epoch = epoch + 1")
    dm.forget_cache()
    _decided({_RESUME})
    rc, said = hub.word(command.abandon)
    assert rc == 1 and "restore --resume" in said, said
    rc, said = hub.word(command.resume)
    assert rc == 0 and restore_journal.load() is None, said


def test_a_restore_begun_without_marks_is_held_and_says_so(hub, monkeypatch):
    _stop(hub, monkeypatch, _SAME, "swapped", new_machine=False)
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        for name in (_names(hub)[0], _names(hub)[2]):
            marks.put(admin, name, None)
    restore_journal.save(replace(restore_journal.load(), restore_id=""))    # as the release before wrote it
    decision = situation.decide_now()
    assert decision.words == () and "no mark of a restore" in decision.why, decision
    for word in (command.resume, command.abandon):
        rc, said = hub.word(word)
        assert rc == 1 and "no mark of a restore" in said, said
    assert _marks_now(hub) == ("U", "-", "U")


def test_marks_that_contradict_each_other_hold_and_name_the_databases(hub, monkeypatch):
    _stop(hub, monkeypatch, _SAME, "swapped", new_machine=False)
    live, _scratch, kept = _names(hub)
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        marks.put(admin, kept, marks.Mark("another", marks.KEPT, marks.LOADED))
    decision = situation.decide_now()
    assert decision.words == () and live in decision.why and kept in decision.why, decision


def test_a_kept_database_dropped_by_hand_leaves_resume_the_only_word(hub, monkeypatch):
    _stop(hub, monkeypatch, _SAME, "bound", new_machine=False)
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        admin.execute(f'DROP DATABASE "{_names(hub)[2]}"')
    assert situation.decide_now().words == (_RESUME,)
    rc, said = hub.word(command.abandon)
    assert rc == 1 and "as it was before" not in said, said
    assert hub.word(command.resume)[0] == 0


def test_a_look_without_the_lock_opens_no_database(hub, monkeypatch):
    _stop(hub, monkeypatch, _SAME, "between the renames", new_machine=False)
    opened: list[str] = []    # databases a look opened
    monkeypatch.setattr(swap, "open_database", lambda _admin, name: opened.append(name))
    assert set(situation.decide_now().words) == {_RESUME, _ABANDON} and opened == []


# resume without the list goes on only once bound: before that the staged files cannot be proven
@pytest.mark.parametrize("word, where", ((command.resume, "bound"), (command.abandon, "swapped")),
                         ids=("resume", "abandon"))
def test_a_lost_file_list_never_says_as_it_was_before(hub, monkeypatch, word, where):
    _stop(hub, monkeypatch, _SAME, where, new_machine=False)
    (files._own_folder() / files.STATE).unlink()
    rc, said = hub.word(word)
    assert rc == 0 and (restore_journal.path().parent / situation.KEPT_PRIOR).is_dir(), said
    assert "The list of the files the restore placed is lost" in said
    assert "as it was before." not in said, said


def test_a_boot_holds_when_the_server_cannot_be_asked(hub, monkeypatch):
    def unreachable(*_a):
        raise OSError("unreachable")

    monkeypatch.setattr(command, "connect", unreachable)
    monkeypatch.setattr(dm, "probe_database", lambda _xml: (dm.DB_NO_ANSWER, "unreachable"))   # the boot's own question
    dm.record_path().unlink()
    _boot()
    assert dm.read_mode().record.reason == dm.RESTORE_INTERRUPTED, dm.read_mode()


def test_a_server_that_accepts_and_says_nothing_is_given_up_on(hub, monkeypatch):
    with contextlib.closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        cfg = replace(conninfo.load_config(), port=listener.getsockname()[1])
        monkeypatch.setattr(conninfo, "load_config", lambda *a, **k: cfg)
        monkeypatch.setattr(conninfo, "_local_host", lambda _cfg: "127.0.0.1")
        monkeypatch.setattr(command, "CONNECT_LIMIT_S", 2)
        with pytest.raises(Exception, match="(?i)time"):
            command.connect("postgres", True)


def test_a_second_command_is_told_that_another_runs(hub):
    path = hub.make()
    with dm.transition_lock():
        rc, said = hub.restore(path)
    assert rc == 1 and "another restore or database command is running" in said, said


def test_whoever_is_not_root_is_given_no_word_that_may_be_wrong(monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: False)
    said = situation.advice()
    assert "datastore verify" in said and "restore --" not in said, said
