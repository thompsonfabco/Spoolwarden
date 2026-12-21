"""The web unit's event outbox (O18, O19) in ENTERPRISE_PG: it stays the web unit's file (a transport queue the web
unit can write while the Hub or the database is away); the Hub's event log in PostgreSQL is the authority. An item
leaves the outbox only after the Hub's store committed it, and a repeated hand-over never makes a second event."""
from __future__ import annotations

import os
import threading

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import datastore_mode as dm
from spoolwarden.events import sink
from spoolwarden.web import event_outbox as eo
from spoolwarden.web.slots import SlotError

posix = pytest.mark.skipif(os.name == "nt", reason="Windows always reads HOME")  # the guard reads no record there
AT = "2026-03-01T10:00:00Z"  # the time of the test events
KIND = "spool.moved"  # a kind the web unit hands over


def _mode(monkeypatch, mode: str) -> None:
    """Pin the database mode of this process."""
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))


def _item(n: int) -> dict:
    """One hand-over item as the Hub's route passes it to the store."""
    return {"kind": KIND, "subject": {"type": "spool", "id": str(n)},
            "actor": {"type": "connector", "id": "web-1", "name": ""},
            "data": {"spool": str(n), "after_location": f"B{n}"}, "now": None, "at": AT}


def _handed(items: list[dict]) -> list[dict]:
    """The items in the shape `events.write_many` takes (the route parses `at` into `now`)."""
    from datetime import datetime
    return [{**{k: v for k, v in it.items() if k != "at"},
             "now": datetime.fromisoformat(it["at"].replace("Z", "+00:00"))} for it in items]


def _stored(st) -> list[dict]:
    """Every spool.moved event in the Hub's log."""
    return st._events_after(0, (KIND,), audit=sink._bookkeeping(), consistency="fresh")


@pytest.fixture
def pg_events(moved_pg, monkeypatch):
    """The Hub's PostgreSQL event store (writes through the helper's task, as the other store tests do)."""
    from spoolwarden.enterprise.store import get as get_store
    monkeypatch.setattr(sink.PgEventStore, "_open_write", staticmethod(lambda _st: get_store("helper").write.helper()))
    return sink.PgEventStore()


# ---- the guard keeps the two files usable in ENTERPRISE_PG, and only them

@posix
def test_outbox_files_work_in_enterprise_pg(tmp_path, monkeypatch):
    _mode(monkeypatch, dm.ENTERPRISE_PG)
    box = eo.Outbox(tmp_path / "web" / "events-outbox.xml")
    box.add(KIND, {"type": "spool", "id": "1"}, None, {"spool": "1"}, AT)
    item, = eo.Outbox(box.path).pending()
    box.reject(item, "invalid")
    assert box.path.is_file() and box.rejected.is_file() and not eo.Outbox(box.path).pending()


@posix
def test_other_web_files_stay_refused_in_enterprise_pg(tmp_path, monkeypatch):
    _mode(monkeypatch, dm.ENTERPRISE_PG)
    for code in ("O16", "C34", "O17", "C29"):
        with pytest.raises(dm.DatastoreRefused) as refused:
            dm.guard_store(code, tmp_path / "web" / "x.xml")
        assert refused.value.reason == "sealed_source"
    assert dm.PG_FILE_EXCEPTIONS == frozenset({"O18", "O19"})


@posix
@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_outbox_still_refused_while_migrating_or_in_recovery(tmp_path, monkeypatch, mode):
    _mode(monkeypatch, mode)
    with pytest.raises(dm.DatastoreRefused):
        eo.Outbox(tmp_path / "web" / "events-outbox.xml").add(KIND, {"type": "spool"}, None, {}, AT)
    assert not (tmp_path / "web").exists()


@posix
@pytest.mark.parametrize("name", ["events-outbox.xml", "events-outbox-rejected.xml"])
def test_a_seal_still_closes_the_outbox_in_enterprise_pg(tmp_path, monkeypatch, name):
    _mode(monkeypatch, dm.ENTERPRISE_PG)
    web = tmp_path / "web"
    web.mkdir()
    dm.seal_path(web / name).write_text("c-1", encoding="utf-8")
    box = eo.Outbox(web / "events-outbox.xml")
    with pytest.raises(dm.DatastoreRefused) as refused:
        box.add(KIND, {"type": "spool", "id": "1"}, None, {}, AT)
        box.reject(box.pending()[0], "invalid")
    assert refused.value.reason == "sealed_source"


# ---- the Hub's store: committed before it answers, never twice

def test_resent_hand_over_is_stored_once(pg_events):
    batch = _handed([_item(1), _item(2)])
    first = pg_events.write_many(batch)
    again = pg_events.write_many(batch)
    assert first == again and all(type(i) is int and i > 0 for i in first)
    assert [e["id"] for e in _stored(pg_events)] == first


def test_partly_stored_batch_resent_completes_without_doubles(pg_events, monkeypatch):
    real = sink.PgEventStore._pg_commit
    calls = []  # the commits tried

    def commit_then_fail(self, ev, *, spool=True):
        calls.append(ev["subject"]["id"])
        if len(calls) == 2:
            from spoolwarden.enterprise.store.errors import StoreUnavailable
            raise StoreUnavailable("database gone", reason="test")
        return real(self, ev, spool=spool)

    batch = _handed([_item(1), _item(2), _item(3)])
    monkeypatch.setattr(sink.PgEventStore, "_pg_commit", commit_then_fail)
    with pytest.raises(Exception):
        pg_events.write_many(batch)
    assert len(_stored(pg_events)) == 1          # item 1 committed, nothing after the failure
    monkeypatch.setattr(sink.PgEventStore, "_pg_commit", real)
    ids = pg_events.write_many(batch)
    stored = _stored(pg_events)
    assert [e["id"] for e in stored] == ids and len(set(ids)) == 3


def test_concurrent_resend_racing_its_first_try_stores_once(pg_events, monkeypatch):
    real = sink.PgEventStore._pg_commit
    started = threading.Event()  # the first try has begun committing

    def slow_commit(self, ev, *, spool=True):
        started.set()
        out = real(self, ev, spool=spool)
        threading.Event().wait(0.2)              # give the resend time to read what is held
        return out

    monkeypatch.setattr(sink.PgEventStore, "_pg_commit", slow_commit)
    batch = _handed([_item(1), _item(2)])
    answers: list[list[int]] = []  # the ids each try answered

    def hand_over():
        answers.append(pg_events.write_many(batch))

    first = threading.Thread(target=hand_over)
    first.start()
    started.wait(5)
    hand_over()
    first.join(10)
    assert len(answers) == 2 and answers[0] == answers[1]
    assert len(_stored(pg_events)) == 2


# ---- the web unit's sender: an item leaves only after the Hub committed it

class _Hub:
    """The Hub's route as the sender sees it: `fail` decides what goes wrong around the store's commit."""

    def __init__(self, store, fail=None):
        self.store, self.fail, self.posts = store, fail, 0

    def post(self, path, body):
        assert path == eo.PATH
        self.posts += 1
        if self.fail == "before":
            raise SlotError("database unavailable", code="store_unavailable", http=503)
        ids = self.store.write_many(_handed([{**e, "actor": e.get("actor") or {"type": "connector", "id": "web-1",
                                                                              "name": ""}} for e in body["events"]]))
        if self.fail == "answer_lost":
            self.fail = None
            raise SlotError("the kit server is not reachable", code="unreachable")
        return {"ok": True, "ids": ids}


def _outbox(tmp_path, n: int) -> eo.Outbox:
    box = eo.Outbox(tmp_path / "web" / "events-outbox.xml")
    for i in range(1, n + 1):
        it = _item(i)
        box.add(it["kind"], it["subject"], it["actor"], it["data"], AT)
    return box


def test_sender_keeps_items_when_the_hub_store_did_not_commit(pg_events, tmp_path):
    box = _outbox(tmp_path, 2)
    sender = eo.Sender(box, _Hub(pg_events, fail="before"))
    assert sender.flush() is False
    assert len(eo.Outbox(box.path).pending()) == 2 and _stored(pg_events) == []


def test_lost_answer_after_commit_is_resent_and_stored_once(pg_events, tmp_path):
    box = _outbox(tmp_path, 2)
    hub = _Hub(pg_events, fail="answer_lost")
    sender = eo.Sender(box, hub)
    assert sender.flush() is False                       # committed, but the answer never came: items stay
    assert len(eo.Outbox(box.path).pending()) == 2 and len(_stored(pg_events)) == 2
    assert sender.flush() is True and hub.posts == 2      # the resend is answered with the stored ids
    assert eo.Outbox(box.path).pending() == [] and len(_stored(pg_events)) == 2


def test_incomplete_answer_leaves_items_queued(tmp_path):
    box = _outbox(tmp_path, 2)

    class Partial:
        def post(self, path, body):
            return {"ok": True, "ids": [5]}               # one id for two items

    assert eo.Sender(box, Partial()).flush() is False
    assert len(eo.Outbox(box.path).pending()) == 2
