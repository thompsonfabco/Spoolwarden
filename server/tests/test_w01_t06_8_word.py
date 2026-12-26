"""D776: every break in the event history that nothing explains is listed and nothing changes; the word for exactly that
list lets the switch on or the conversion go on and is kept in the trail; what the notes and files show and the trail
does not hold is named. With a real PostgreSQL."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

import pytest

from test_w01_t06_8_chain import RUN, History, _edit, connection, no_late_note, superuser  # noqa: F401 - fixtures
from test_w01_t06_8_trail import _activate, _ago, _keep, _new_database, _stored, _verdict

from spoolwarden.enterprise.store import conversion_validate as cv, event_import, trail_word
from spoolwarden.import_adapters import events
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.inventory import import_look

CODE = re.compile(r"--trail-word ([0-9A-F]{5}-[0-9A-F]{5})")    # the word the stop message prints


@pytest.fixture(autouse=True)
def word_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(trail_word, "_path", lambda: tmp_path / trail_word.WORD_FILE)    # the mode record itself stays as it is


@pytest.fixture
def history(split_enterprise, connection) -> History:
    return History(split_enterprise, connection)


def _rows(history) -> int:
    return history.connection.execute("SELECT count(*) FROM audit.event").fetchone()[0]


def _stop(history) -> tuple[str, str]:
    """The switch on stops and changes nothing: (its words, the code)."""
    before = _rows(history)
    with pytest.raises(event_import.SwitchOnStopped) as stopped:
        history.on()
    assert _rows(history) == before
    words = str(stopped.value)
    assert "no event was imported" in words and trail_word.MEANING in words
    return words, CODE.search(words)[1]


def _notes(history) -> str:
    found = _verdict(history)
    assert found.ok, (found.broken_id, found.breaks)
    return "\n".join(found.notes)


def _files(history, count: int = 6) -> list[int]:
    """database, off, `count` file events."""
    history.off()
    history.on()
    history.stored()
    history.off()
    return [history.filed() for _ in range(count)]


def _take_out(history, *idents: int) -> None:
    for ident in idents:
        # the line break left behind keeps the size from matching an earlier one: the month cache is keyed by size
        # and time, and both can repeat within one step of the file clock
        _edit(history, ident, lambda block: "\n")


def test_a_break_is_listed_and_its_word_lets_the_switch_on_go_on(history):
    ids = _files(history)
    _take_out(history, ids[2])
    words, code = _stop(history)
    assert f"not explained: events {ids[2]} to {ids[2]};" in words
    assert _verdict(history).ok                     # before: the database's own trail, untouched
    trail_word.give(code.lower(), "owner")
    history.on()
    assert f"events {ids[2]} to {ids[2]}: not explained" in _notes(history)
    assert "accepted by owner" in _notes(history)
    trail_word.clear()
    history.stored()
    history.off()
    history.filed()
    history.on()                                    # no word is needed a second time
    assert "not explained" in _notes(history)
    history.off()
    history.filed()
    _done, report = history.convert()
    assert report.ok
    _activate(history)
    assert "not explained" in _notes(history)


def test_a_wrong_word_an_old_one_and_one_more_missing_id_change_nothing(history):
    ids = _files(history)
    _take_out(history, ids[1])
    _words, code = _stop(history)
    trail_word.give("00000-00000", "owner")
    assert _stop(history)[1] == code
    _take_out(history, ids[2])                      # one more id in the same break
    trail_word.give(code, "owner")
    assert _stop(history)[1] != code


def test_two_breaks_are_one_list_and_one_word(history):
    ids = _files(history)
    _take_out(history, ids[1])
    _words, first = _stop(history)
    _take_out(history, ids[4])
    trail_word.give(first, "owner")                 # a break that appeared after the list
    words, both = _stop(history)
    assert both != first and words.count("not explained:") == 2
    trail_word.give(both, "owner")
    history.on()
    assert _notes(history).count(": not explained;") == 2


class _Killed(Exception):
    """The process ends here."""


def test_a_kill_between_the_word_and_the_record_leaves_nothing(history, monkeypatch):
    ids = _files(history)
    _take_out(history, ids[2])
    code = _stop(history)[1]
    trail_word.give(code, "owner")
    before = _rows(history)
    with monkeypatch.context() as killed:
        def die(*_args, **_kw):
            raise _Killed
        killed.setattr(event_import, "append_pruned", die)
        with pytest.raises(_Killed):
            history.on()
    assert _rows(history) == before
    history.on()
    assert "not explained" in _notes(history)


def test_the_conversion_lists_the_break_and_takes_the_word(history):
    ids = _files(history)
    _take_out(history, ids[2])
    _done, report = history.convert()
    assert not report.ok
    code = CODE.search(report.way_on)[1]
    assert "datastore migrate --resume" in report.way_on
    trail_word.give(code, "root")
    report = cv.validate(history.connection, RUN, history.source, events.ADAPTERS)    # `migrate --resume`
    assert report.ok, report.findings
    _activate(history)
    assert f"events {ids[2]} to {ids[2]}: not explained" in _notes(history)


def test_a_word_nothing_asked_for_records_nothing(history):
    _files(history)
    trail_word.give("12345-ABCDE", "owner")
    history.on()
    assert "not explained" not in _notes(history)


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_a_word_file_others_can_write_is_no_word(history):
    trail_word.give("12345-ABCDE", "owner")
    trail_word._path().chmod(0o666)
    assert trail_word.given() == ("", "")


def _upgraded_from_the_release(superuser) -> None:
    """As a database a released version made: its migrations are older than the first one after it."""
    superuser.execute("UPDATE ops.schema_migration SET applied_at = '2000-01-01' WHERE version <= %s",
                      (trail_word.BEFORE_MIGRATION,))
    superuser.execute("UPDATE ops.schema_migration SET applied_at = now() + interval '1 hour' WHERE version > %s",
                      (trail_word.BEFORE_MIGRATION,))


@pytest.mark.parametrize("made", ["by a release", "by this version"])
def test_a_gap_the_database_already_held_is_an_older_versions(history, superuser, made):
    """Finding 1: the release imported over a gap its retention left and wrote no record."""
    history.off()
    history.on()
    history.stored()
    history.off()
    ids = [history.filed() for _ in range(3)]
    history.on()                                     # what follows the gap came from the files
    superuser.execute("DELETE FROM audit.event WHERE id = %s", (ids[1],))
    if made == "by a release":
        _upgraded_from_the_release(superuser)
    history.off()
    history.filed()
    if made == "by this version":
        _stop(history)
        return
    history.on()
    assert f"events {ids[1]} to {ids[1]} (1 ids) are missing; an earlier version" in _notes(history)


def test_a_month_a_wrong_clock_removed_between_kept_ones_passes(history):
    """Finding 2."""
    _keep(3650)
    history.off()
    history.on()
    history.off()
    first = history.filed(now=_ago(100))
    gone = history.filed(now=_ago(2500))
    history.filed(now=_ago(40))
    EventStore(history.folder).prune(400, now=datetime.now(timezone.utc))
    assert gone == first + 1
    history.on()
    assert f"events {gone} to {gone} (1 ids) are missing; the file store's record" in _notes(history)


def test_file_events_passed_over_are_named_and_the_conversion_agrees(history, superuser):
    """Finding 3."""
    history.off()
    history.on()
    history.off()
    ids = [history.filed(), history.filed()]
    superuser.execute("UPDATE audit.chain_head SET last_id = last_id + 20000")
    history.on()
    assert f"events {ids[0]}-{ids[1]} are in the event files and were not taken" in _notes(history)
    history.off()
    history.filed()
    _done, report = history.convert()
    assert report.ok, report.findings


def test_events_of_a_lost_database_are_named_without_a_later_file_event(history, superuser):
    """Finding 4."""
    history.off()
    history.on()
    ids = [history.stored() for _ in range(3)]
    history.off()
    _new_database(superuser)
    history.on()
    assert re.search(rf"events [\d,-]*{ids[-1]} are named by the event files", _notes(history))


def test_a_gap_a_release_imported_over_passes(history, superuser):
    """Finding 1 as a release leaves it: file events its retention removed, then its switch on over the gap, with the
    chain merge naming the removed event as the file branch's base."""
    _keep(3650)
    history.off()
    history.on()
    history.stored()
    history.off()
    ids = [history.filed() for _ in range(4)]
    _take_out(history, *ids[:2])
    trail_word.give(_stop(history)[1], "owner")
    with pytest.MonkeyPatch.context() as release:      # the release looked at no gap and wrote no record
        release.setattr(event_import, "append_pruned", lambda *_a, **_kw: None)
        release.setattr(cv, "_verdict", lambda *_a: type("Ok", (), {"ok": True, "breaks": ()})())
        history.on()
    trail_word.clear()
    _upgraded_from_the_release(superuser)
    assert not _verdict(history).ok
    history.off()
    history.filed()
    history.on()
    assert f"events {ids[0]} to {ids[1]} (2 ids) are missing; an earlier version" in _notes(history)


def test_a_start_the_database_already_lacked_is_an_older_versions(history, superuser):
    """Finding 1, a quiet home Hub: what the release imported starts after events its retention removed."""
    history.off()
    history.on()
    history.off()
    ids = [history.filed() for _ in range(3)]
    history.on()
    superuser.execute("DELETE FROM audit.event WHERE id <= %s", (ids[0],))
    _upgraded_from_the_release(superuser)
    history.off()
    history.filed()
    history.on()
    assert re.search(rf"events \d+ to {ids[0]} \(\d+ ids\) are missing; an earlier version", _notes(history))


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "release"])
def test_the_look_leaves_out_a_file_event_that_was_passed_over(history, superuser, tmp_path, recorded):
    history.off()
    history.on()
    history.off()
    history.filed()
    superuser.execute("UPDATE audit.chain_head SET last_id = last_id + 20000")
    with pytest.MonkeyPatch.context() as release:
        if not recorded:    # a release's switch on passed the event over and wrote no record
            release.setattr(event_import, "append_pruned", lambda *_a, **_kw: None)
        history.on()
    history.off()
    history.filed()
    history.convert()
    asked = tuple(q for q in import_look.QUESTIONS if q.name == "events")
    found = import_look.look(history.connection, history.source, run_id=RUN, questions=asked, work=tmp_path / "look")
    assert found.ok, found.differences
