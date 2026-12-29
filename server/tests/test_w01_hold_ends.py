"""A start that finds no record and cannot ask PostgreSQL holds the Hub (D667). check-start ends that hold once the
server answers and shows no restore; a hold with a journal, a mark or a kept copy behind it stays."""
from __future__ import annotations

import contextlib

import pytest

from spoolwarden import datastore_mode as dm, datastore_status, safe_fs
from spoolwarden.enterprise.store.restore import command, marks, situation
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_t08_3_pg import hub    # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]


def _boot() -> dm.Record:
    dm.forget_cache()
    dm.check_start()
    dm.forget_cache()
    return dm.read_mode().record


def _held_unasked(monkeypatch) -> dm.Record:
    """The record a start writes when the record is gone and the server cannot be asked."""
    dm.record_path().unlink()

    def down(*_a, **_k):
        raise OSError("the server is down")

    with monkeypatch.context() as patch:
        patch.setattr(command, "connect", down)
        patch.setattr(dm, "probe_database", lambda _xml: (dm.DB_NO_ANSWER, "the server is down"))
        held = _boot()
        assert (held.mode, held.reason) == (dm.RECOVERY_REQUIRED, dm.RESTORE_INTERRUPTED)
        assert _boot() == held    # still down: still held
    return held


@contextlib.contextmanager
def _database(hub, suffix: str, mark: marks.Mark | None):
    """A database named for the Hub's with `suffix`, carrying `mark`; dropped afterwards."""
    name = hub.epg.dbname + suffix
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        if mark:
            marks.put(admin, name, mark)
    try:
        yield
    finally:
        with contextlib.closing(hub.raw("postgres", True)) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _no_row(hub) -> None:
    """The Hub as before its move to PostgreSQL: the schema with no cutover row."""
    with contextlib.closing(hub.raw(hub.epg.dbname, True)) as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("DELETE FROM sw_meta.datastore_singleton")


def test_the_hold_ends_when_the_server_answers(hub, monkeypatch):
    _no_row(hub)
    _held_unasked(monkeypatch)
    now = _boot()
    assert (now.mode, now.reason, now.generation) == (dm.LEGACY_SPLIT, "", 2)


def test_a_cutover_row_takes_the_place_of_the_hold(hub, monkeypatch):
    _held_unasked(monkeypatch)
    now = _boot()
    assert (now.mode, now.reason) == (dm.RECOVERY_REQUIRED, "cutover_row")    # rebind goes on from here


def test_establish_leaves_the_hold(hub, monkeypatch):
    _no_row(hub)
    held = _held_unasked(monkeypatch)
    dm.establish(recompute=True, refuse_leftover=False)
    dm.forget_cache()
    assert dm.read_mode().record == held


@pytest.mark.parametrize("evidence", ["journal", "scratch mark", "kept copy", "unmarked kept copy"])
def test_evidence_of_a_restore_still_holds(hub, monkeypatch, evidence):
    _no_row(hub)
    held = _held_unasked(monkeypatch)
    there = {
        "journal": contextlib.nullcontext(),
        "scratch mark": _database(hub, "_restore", marks.Mark("r1", marks.SCRATCH, marks.NEW)),
        "kept copy": _database(hub, "_before_restore", marks.Mark("r1", marks.KEPT, marks.DONE)),
        "unmarked kept copy": _database(hub, "_before_restore", None),
    }[evidence]
    if evidence == "journal":
        restore_journal.path().write_text("damaged", encoding="utf-8")
    with there:
        assert _boot() == held


def _told() -> tuple[str, str, str]:
    """The held words, what verify says to do, and the action id of status, page and app."""
    dm.forget_cache()
    fixes = [line for line in dm.verify()[1] if line.startswith(("fix:", "restore:", "revalidate"))]
    return dm.restore_held_text(), " ".join(fixes), datastore_status.action_id(dm.read_mode())


def test_the_way_out_is_named_and_runs(hub, monkeypatch):
    _no_row(hub)
    held = _held_unasked(monkeypatch)

    def down(*_a, **_k):
        raise OSError("the server is down")

    with monkeypatch.context() as patch:    # server down: start it, then revalidate
        patch.setattr(command, "connect", down)
        patch.setattr(dm, "probe_database", lambda _xml: (dm.DB_NO_ANSWER, "the server is down"))
        words, fixes, _ident = _told()
        assert "make it answer (`sudo systemctl start postgresql@" in words, words
        assert words.endswith("Then run `sudo spoolwarden datastore revalidate`"), words
        assert "fix: sudo spoolwarden datastore revalidate" not in fixes
        with pytest.raises(dm.DatastoreRefused):
            dm.revalidate()
        assert dm.read_mode().record == held

    words, fixes, ident = _told()    # server back
    assert words.endswith(dm.ACTIONS["recovery_required"]) and "restore --" not in words, words
    assert fixes == "fix: sudo spoolwarden datastore revalidate" and ident == "recovery_required"
    assert dm.revalidate().written

    words, fixes, ident = _told()    # after it
    assert (words, ident, dm.read_mode().mode) == ("", "", dm.LEGACY_SPLIT), (words, fixes)


@pytest.mark.parametrize("evidence", ["journal", "scratch mark"])
def test_revalidate_refuses_over_a_restore(hub, monkeypatch, evidence):
    _no_row(hub)
    held = _held_unasked(monkeypatch)
    there = contextlib.nullcontext()
    if evidence == "journal":
        restore_journal.path().write_text("damaged", encoding="utf-8")
    else:
        there = _database(hub, "_restore", marks.Mark("r1", marks.SCRATCH, marks.NEW))
    with there:
        assert dm.ACTIONS["recovery_required"] not in dm.restore_held_text()
        with pytest.raises(dm.DatastoreRefused):
            dm.revalidate()
        dm.forget_cache()
        assert dm.read_mode().record == held


def test_a_hold_a_restore_wrote_stays(hub):
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.RECOVERY_REQUIRED, reason=dm.RESTORE_INTERRUPTED,
                                  earlier_mode=dm.LEGACY_SPLIT))
    before = _boot()
    assert (before.reason, before.generation) == (dm.RESTORE_INTERRUPTED, 1)


@pytest.mark.parametrize("error", [ImportError("no psycopg"), PermissionError("not the postgres account")])
def test_the_held_words_name_no_start_when_nothing_was_asked(hub, monkeypatch, error):
    _no_row(hub)
    _held_unasked(monkeypatch)

    def cannot(*_a, **_k):
        raise error

    monkeypatch.setattr(command, "connect", cannot)
    monkeypatch.setattr(situation.helper_client, "root_process", lambda: True)
    words = situation.advice()
    assert "systemctl" not in words and "cannot be read" in words, words
