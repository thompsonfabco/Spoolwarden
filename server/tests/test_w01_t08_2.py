"""T08-2: the restore journal. AT08-9: a stopped restore is taken up or abandoned only for the same archive under the
same record, and nothing is replayed into a live database."""
from __future__ import annotations

import contextlib
from dataclasses import replace
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.enterprise.store.restore import swap as restore_swap

LIVE, SCRATCH, KEPT = "spool", "spool_restore", "spool_kept"    # made-up database names
BEFORE = {LIVE, SCRATCH}         # no rename yet
HALF = {SCRATCH, KEPT}           # between the two
DONE = {LIVE, KEPT}              # both done


def _journal(**over) -> restore_journal.Journal:
    return restore_journal.Journal("a" * 64, "c" * 32, dm.ENTERPRISE_PG, "c" * 32, 4, LIVE, SCRATCH, KEPT, **{"restore_id": "r1", **over})


def _state(mode=dm.ENTERPRISE_PG, cutover="c" * 32, generation=4):
    return SimpleNamespace(mode=mode, record=SimpleNamespace(cutover_id=cutover, generation=generation, reason=""))


def _refused(code, call, *args, **kwargs) -> None:
    with pytest.raises(restore_journal.Refused) as refused:
        call(*args, **kwargs)
    assert refused.value.code == code


def test_the_journal_is_read_back_as_it_was_written(tmp_path):
    target = tmp_path / restore_journal.NAME
    assert restore_journal.load(target) is None
    done = restore_journal.completed(_journal(), target)
    assert restore_journal.load(target) == done
    target.write_text("<restore phase='half")
    _refused("journal", restore_journal.load, target)


def test_a_step_follows_a_finished_step_only(tmp_path):
    target = tmp_path / restore_journal.NAME
    _refused("order", restore_journal.intend, _journal(), "scratch-created", target)
    made = restore_journal.intend(_journal(done=True), "scratch-created", target)
    assert not restore_journal.load(target).done
    assert restore_journal.intend(made, "scratch-created", target) == made      # begun again after a stop
    _refused("order", restore_journal.intend, replace(made, done=True), "target-verified", target)


@pytest.mark.parametrize("state,code", [
    (_state(mode=dm.LEGACY_SPLIT), "mode"), (_state(mode=dm.RECOVERY_REQUIRED), "mode"),
    (_state(cutover="d" * 32), "binding"), (_state(generation=5), "binding")])
def test_a_changed_record_refuses_resume_and_abandon(state, code):
    _refused(code, restore_journal.recheck, _journal(phase="loaded"), "a" * 64, state)


def test_after_the_first_rename_recovery_required_is_expected_and_another_archive_is_not():
    journal = _journal(phase="rename-live")
    restore_journal.recheck(journal, "a" * 64, _state(mode=dm.RECOVERY_REQUIRED))
    _refused("archive", restore_journal.recheck, journal, "b" * 64, _state())


def test_a_boot_between_the_renames_counts_the_generation_up_and_is_still_resumed():
    journal = _journal(phase="rename-scratch")
    later = journal.start_generation + 1
    restore_journal.recheck(journal, "a" * 64, _state(mode=dm.RECOVERY_REQUIRED, generation=later))
    _refused("binding", restore_journal.recheck, journal, "a" * 64, _state(generation=later))


def test_the_database_names_say_how_far_the_swap_is():
    journal = _journal(phase="rename-scratch")
    assert [restore_journal.swap_state(journal, found) for found in (BEFORE, HALF, DONE)] == ["before", "half", "done"]
    _refused("databases", restore_journal.swap_state, journal, {LIVE, SCRATCH, KEPT})
    _refused("databases", restore_journal.swap_state, journal, {KEPT})


def test_abandon_gives_the_names_back_and_is_refused_once_bound():
    journal = _journal(phase="rename-scratch")
    steps = restore_journal.abandon_steps
    assert steps(journal, BEFORE, bound=False) == ("drop-scratch",)
    assert steps(journal, HALF, bound=False) == ("name-kept-live", "drop-scratch")
    assert steps(journal, DONE, bound=False) == ("name-live-scratch", "name-kept-live", "drop-scratch")
    _refused("bound", steps, _journal(phase="swapped", done=True), DONE, bound=True)
    _refused("bound", steps, _journal(phase="rebound", done=True), DONE, bound=False)


class Cluster:
    """The superuser's connection over a set of database names; renames and drops change the set."""

    def __init__(self, *names: str):
        self.names = set(names)         # the databases there are
        self.fail_at = ""               # a statement holding this text raises, as a stop would
        self.closed: set[str] = set()   # those that take no connection
        mark = "spoolwarden-restore 1 r1 kept loaded"    # the restore's own: every rename and drop asks for it
        self.comments = {name: mark for name in names}    # the comment on each database

    def transaction(self):
        return contextlib.nullcontext()

    def execute(self, statement, params=None):
        text = statement if isinstance(statement, str) else statement.as_string(None)
        if self.fail_at and self.fail_at in text:
            raise KeyboardInterrupt
        words = text.split('"')
        if "ALLOW_CONNECTIONS false" in text:
            self.closed.add(words[1])
        elif "ALLOW_CONNECTIONS true" in text:
            self.closed.discard(words[1])
        if "RENAME TO" in text:
            self.names.remove(words[1])
            self.names.add(words[3])
            self.comments[words[3]] = self.comments.pop(words[1], None)
        elif text.startswith("DROP DATABASE"):
            self.names.remove(words[1])
        elif text.startswith("COMMENT ON DATABASE"):
            self.comments[words[1]] = None if text.endswith("NULL") else text.split("'")[1]
        with_comment = "shobj_description" in text
        return SimpleNamespace(fetchall=lambda: [(name, self.comments.get(name)) if with_comment else (name,)
                                                 for name in self.names])


@pytest.mark.parametrize("stop", ['"spool" RENAME', '"spool_restore" RENAME'])
def test_a_stopped_swap_is_taken_up_and_keeps_the_old_database(tmp_path, stop):
    target = tmp_path / restore_journal.NAME
    cluster = Cluster(*BEFORE)
    cluster.fail_at = stop
    with pytest.raises(KeyboardInterrupt):
        restore_swap.swap(cluster, _journal(phase="target-verified", done=True), target)
    cluster.fail_at = ""
    swapped = restore_swap.swap(cluster, restore_journal.load(target), target)
    assert (swapped.phase, swapped.done, cluster.names) == ("swapped", True, DONE)
    assert LIVE not in cluster.closed


@pytest.mark.parametrize("found", [BEFORE, HALF, DONE])
def test_abandon_leaves_the_old_database_under_its_name(found):
    cluster = Cluster(*found)
    restore_swap.abandon(cluster, _journal(phase="rename-scratch"), bound=False)
    assert cluster.names == {LIVE}


def test_a_bound_restore_is_not_taken_back():
    cluster = Cluster(*DONE)
    _refused("bound", restore_swap.abandon, cluster, _journal(phase="swapped", done=True), bound=True)
    assert cluster.names == DONE
