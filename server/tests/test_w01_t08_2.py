"""T08-2: the restore journal. AT08-9: a stopped restore is taken up or abandoned only for the same archive under the
same record, and nothing is replayed into a live database."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store.restore import journal as restore_journal

LIVE, SCRATCH, KEPT = "spool", "spool_restore", "spool_kept"    # made-up database names
BEFORE = {LIVE, SCRATCH}         # no rename yet
HALF = {SCRATCH, KEPT}           # between the two
DONE = {LIVE, KEPT}              # both done


def _journal(**over) -> restore_journal.Journal:
    return restore_journal.Journal("a" * 64, "c" * 32, dm.ENTERPRISE_PG, "c" * 32, 4, LIVE, SCRATCH, KEPT, **over)


def _state(mode=dm.ENTERPRISE_PG, cutover="c" * 32, generation=4):
    return SimpleNamespace(mode=mode, record=SimpleNamespace(cutover_id=cutover, generation=generation))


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
