"""T05-4: in ENTERPRISE_PG an event that records a data change is inserted in the change's own transaction (AT05-4).

Both commit or roll back together; a retry records both once; a failed event insert fails the change and nothing is
spooled; webhooks and readers act only after the commit. The file modes keep logging and dropping a failed event."""
from __future__ import annotations

from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import config, event_sink, events, library, moved_store
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.repos import events as events_repo

_ENTRY = Path(__file__).parent / "data/library/library/elegoo/petg-cf.json"    # a valid sample from the catalog
_KIND = "catalog.changed"                                                       # the event the library sends


class _Forced(RuntimeError):
    """The failure injected after the event insert and before the commit."""


@pytest.fixture
def pg_events(moved_pg, monkeypatch):
    """ENTERPRISE_PG with the event store as the sink, and a record of anything sent to the audit spool."""
    config.save({"modules": {"enterprise": True}})
    assert isinstance(events.store(), events.PgEventStore)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    spooled: list[dict] = []    # every event handed to the audit spool during the test
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw))
    return spooled


def _catalog_events() -> list[dict]:
    return [e for e in events.read(limit=500, kinds=[_KIND])["events"] if e["kind"] == _KIND]


def _local_ids() -> list[str]:
    return [row["id"] for row in library.local_list().get("entries", [])]


def _fail_after_insert(monkeypatch) -> list[int]:
    """Make every joined event insert succeed, then raise: the failure point of AT05-4. Gives the ids inserted."""
    inserted: list[int] = []    # ids the database gave the events before the forced failure
    original = events.PgEventStore._pg_join

    def joined_then_fail(self, tx, ev, at_dt, cond_tuple):
        out = original(self, tx, ev, at_dt, cond_tuple)
        assert out["id"] > 0
        inserted.append(out["id"])
        raise _Forced("forced after the event insert")

    monkeypatch.setattr(events.PgEventStore, "_pg_join", joined_then_fail)
    return inserted


def test_at05_4_rollback_after_event_insert_keeps_neither_and_retry_records_once(pg_events, monkeypatch):
    with monkeypatch.context() as m:
        inserted = _fail_after_insert(m)
        with pytest.raises(_Forced):
            library.add_local(_ENTRY.read_bytes())
        assert len(inserted) == 1
    assert _catalog_events() == []
    assert _local_ids() == []
    assert pg_events == []

    _, line = library.add_local(_ENTRY.read_bytes())
    got = _catalog_events()
    assert [(e["data"]["what"], e["data"]["entry"]) for e in got] == [("entry_added", line)]
    assert len(_local_ids()) == 1
    assert pg_events == []


def test_at05_4_raw_write_and_event_roll_back_together(pg_events):
    def change(fail: bool) -> None:
        with moved_store.write() as tx:
            library._local_table().put(tx, {"entry_id": "acme--probe", "body": {"vendor": "Acme"}})
            event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "acme--probe"})
            if fail:
                raise _Forced("after the insert, before the commit")

    with pytest.raises(_Forced):
        change(True)
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--probe") is None
    assert _catalog_events() == []

    change(False)
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--probe") is not None
    assert len(_catalog_events()) == 1


def test_failed_event_insert_fails_the_change_and_is_never_spooled(pg_events, monkeypatch):
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    def refuse(*_a, **_k):
        raise StoreUnavailable("event insert refused", reason="test")

    with monkeypatch.context() as m:
        m.setattr(events_repo, "append_via_api", refuse)
        with pytest.raises(StoreUnavailable):
            library.add_local(_ENTRY.read_bytes())
    assert _local_ids() == []
    assert pg_events == []


def test_remove_local_rolls_back_with_its_event(pg_events, monkeypatch):
    library.add_local(_ENTRY.read_bytes())
    (entry_id,) = _local_ids()
    with monkeypatch.context() as m:
        _fail_after_insert(m)
        with pytest.raises(_Forced):
            library.remove_local(entry_id)
    assert _local_ids() == [entry_id]
    assert [e["data"]["what"] for e in _catalog_events()] == ["entry_added"]
    assert library.remove_local(entry_id) is True
    assert [e["data"]["what"] for e in _catalog_events()] == ["entry_added", "entry_removed"]


def test_tx_event_of_a_change_is_not_spooled_on_failure(pg_events, monkeypatch):
    from spoolwarden.enterprise.store import tx as tx_module

    def refuse(self, ev):
        raise RuntimeError("event_append refused")

    with monkeypatch.context() as m:
        m.setattr(tx_module.Tx, "_append_event_sql", refuse)
        with pytest.raises(Exception):
            with moved_store.write() as tx:
                library._local_table().put(tx, {"entry_id": "acme--queued", "body": {"vendor": "Acme"}})
                tx.event(_KIND, {"type": "hub", "id": "", "name": ""}, {"type": "hub", "id": "", "name": ""},
                         {"what": "entry_added", "entry": "acme--queued"})
    with moved_store.read() as tx:
        assert library._local_table().get(tx, "acme--queued") is None
    assert pg_events == []


def test_webhooks_and_capture_act_only_after_commit(pg_events, monkeypatch):
    from spoolwarden import webhooks
    queued: list[int] = []      # event ids handed to the webhook queue
    monkeypatch.setattr(webhooks, "check_delivery", lambda kind, subject: True)
    monkeypatch.setattr(webhooks, "enqueue", lambda ev: queued.append(ev["id"]))

    with event_sink.capture() as seen:
        with pytest.raises(_Forced):
            with moved_store.write():
                event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"})
                raise _Forced("rolled back")
        assert queued == [] and seen == []

        with moved_store.write():
            ev = event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"})
            assert queued == [] and seen == []      # inserted, not yet committed
        assert queued == [ev["id"]] and [e["id"] for e in seen] == [ev["id"]]


def test_nested_write_joins_and_after_commit_waits_for_the_outer(pg_events):
    ran: list[str] = []     # after-commit effects in the order they ran
    with moved_store.write() as outer:
        with moved_store.write() as inner:
            assert inner is outer and moved_store.event_tx() is outer
            assert moved_store.after_commit(lambda: ran.append("inner"))
        assert ran == []
    assert ran == ["inner"] and moved_store.event_tx() is None
    assert moved_store.after_commit(lambda: None) is False


def test_file_mode_event_failure_is_still_logged_and_dropped(monkeypatch):
    class Broken:
        def write(self, *a, **k):
            raise OSError("event store not writable")

    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(Broken()))
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    monkeypatch.setattr("spoolwarden.webhooks.check_delivery", lambda kind, subject: True)
    assert moved_store.event_tx() is None
    assert event_sink.emit(_KIND, {"type": "hub"}, {"what": "entry_added", "entry": "a--b"}) is None
