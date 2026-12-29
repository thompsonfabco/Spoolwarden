"""The share queue state (O22) in ENTERPRISE_PG: one row of delivery.share_state per record; HOME keeps share.xml."""
from __future__ import annotations

import importlib

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import intake_history, moved_store, share_queue
from spoolwarden.profiles import statexml

RID = "0123456789ab"  # a record id of the history's form
OTHER = "ba9876543210"  # a second record id


@pytest.fixture(autouse=True)
def share_env(tmp_path, monkeypatch):
    """Settings and state folders of this test's own."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))


def _record(rid: str = RID):
    """The record's folder, as a saved record has it (the state of the share queue goes beside it)."""
    folder = intake_history._dir(rid)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _stored(rid: str = RID) -> None:
    """`_record` and, in the database, the record's row: share state is written only for a record that exists."""
    _record(rid)
    with moved_store.transaction("S15") as tx:
        intake_history._repo().publish(tx, {"id": rid, "version": 0}, [], 0.0)


def _rows(rid: str) -> list[tuple]:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT entries, failed_reason, failed_at FROM delivery.share_state WHERE record_id = %s", [rid])
        return tx.cur.fetchall()


def _no_files(rid: str = RID) -> bool:
    path = share_queue._path(rid)
    return not path.exists() and not statexml.xml_path(path).exists()


def test_home_keeps_the_file_and_never_opens_the_database(monkeypatch):
    def _no_db(*_a, **_k):
        raise AssertionError("HOME opened the database")

    monkeypatch.setattr(moved_store, "read", _no_db)
    monkeypatch.setattr(moved_store, "write", _no_db)
    _record()
    share_queue._write(RID, {"entries": {RID: "e1"}, "failed": None})
    assert statexml.xml_path(share_queue._path(RID)).is_file()
    assert share_queue.state(RID) == {"state": "waiting", "reason": None, "entries": 1}
    share_queue._fail(RID, share_queue._read(RID), "r" * 500)
    assert share_queue.state(RID)["reason"] == "r" * 300
    share_queue._write(RID, {"entries": {}, "failed": None})
    assert _no_files()
    assert share_queue.state(RID) == {"state": "none", "reason": None, "entries": 0}
    assert share_queue.forget([RID]) == 0


def test_pg_state_survives_a_restart_and_no_file_is_written(moved_pg):
    _stored()
    share_queue._write(RID, {"entries": {RID: "e1", RID + ".1": None}, "failed": None})
    restarted = importlib.reload(share_queue)
    assert restarted.state(RID) == {"state": "waiting", "reason": None, "entries": 2}
    assert restarted._read(RID) == {"entries": {RID: "e1", RID + ".1": None}, "failed": None}
    assert len(_rows(RID)) == 1 and _no_files()


def test_pg_a_retry_keeps_one_row_and_cuts_the_reason(moved_pg):
    _stored()
    st = share_queue._read(RID)
    for _ in range(3):
        share_queue._fail(RID, st, "x" * 500, share_queue._snapshot(st))
        st = share_queue._read(RID)
    (row,) = _rows(RID)
    assert row[0] == {} and row[1] == "x" * 300 and row[2]
    assert share_queue.state(RID) == {"state": "not_queued", "reason": "x" * 300, "entries": 0}


def test_pg_a_write_keeps_what_another_process_added_meanwhile(moved_pg):
    _stored()
    share_queue._write(RID, {"entries": {RID: "e1"}, "failed": None})
    base = share_queue._read(RID)
    mine = share_queue._snapshot(base)
    share_queue._write(RID, {"entries": {RID: "e1", RID + ".1": "e2"}, "failed": None}, base)   # the other process
    mine["entries"].pop(RID)                                                                    # this run: Undo
    share_queue._write(RID, mine, base)
    assert share_queue._read(RID) == {"entries": {RID + ".1": "e2"}, "failed": None}


def test_pg_both_empty_removes_the_row_and_forget_takes_only_the_named_records(moved_pg):
    _stored()
    _stored(OTHER)
    share_queue._write(RID, {"entries": {RID: "e1"}, "failed": None})
    share_queue._write(RID, {"entries": {}, "failed": None}, share_queue._read(RID))
    assert _rows(RID) == []
    share_queue._write(RID, {"entries": {RID: "e1"}, "failed": None})
    share_queue._write(OTHER, {"entries": {OTHER: "e2"}, "failed": None})
    orphan = "aaaaaaaaaaaa"   # a row with no record folder, as every record in the database has
    with moved_store.write() as tx:
        share_queue._TABLE.put(tx, {"record_id": orphan, "entries": {orphan: "e3"}})
    assert share_queue.forget([RID]) == 1
    assert _rows(RID) == [] and len(_rows(orphan)) == 1 and len(_rows(OTHER)) == 1


def test_pg_an_unreachable_database_is_never_nothing_queued(moved_unreachable):
    _record()
    with pytest.raises(moved_store.Unreachable):
        share_queue.state(RID)
    with pytest.raises(moved_store.Unreachable):
        share_queue._write(RID, {"entries": {}, "failed": None})
    with pytest.raises(moved_store.Unreachable):
        share_queue.forget([RID])


def test_forget_without_the_records_folder_keeps_every_other_row(moved_pg, tmp_path, monkeypatch):
    _stored()
    share_queue._write(RID, {"entries": {RID: "e1"}, "failed": None})
    monkeypatch.setattr(intake_history, "_root", lambda: tmp_path / "not-mounted")    # not seen is not deleted
    assert share_queue.forget([]) == 0
    assert share_queue.state(RID)["entries"] == 1
    assert share_queue.forget([RID]) == 1    # a record said to be deleted still goes
