"""What the watcher and the Checks make of rows that cannot be read, and the outage note (D611); no database.

The same states against a real cluster: at02/outage_cases.py."""
import contextlib
import threading
import time
from datetime import datetime, timezone

import pytest

from spoolwarden import config, database_ask, datastore_mode as dm, events, report, status, watch
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import (RestorePendingError, RoleCheckError, SchemaIncompatibleError,
                                                 StoreBusy, StoreUnavailable)


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(database_ask, "_HEARD", [])     # what an earlier test left of this process's answers
    monkeypatch.setattr(database_ask, "_LAST", [])
    monkeypatch.setattr(pool, "_POOLED_ASK", {})


@pytest.mark.parametrize("error, why", [
    (StoreBusy(), "pool_exhausted"),
    (RestorePendingError(), "restore_incomplete"),
    (SchemaIncompatibleError("old"), "schema_incompatible"),
    (RoleCheckError("role", check="superuser"), "superuser"),
    (StoreUnavailable(reason="policy_missing"), "policy_missing"),
    (StoreUnavailable(reason="schema_unknown"), "schema_unknown"),
    (StoreUnavailable(reason="57014"), "57014"),
])
def test_a_database_that_answered_is_unread_and_not_away(error, why):
    with database_ask.once():
        database_ask.missed(error)
        assert not database_ask.away() and database_ask.unread() == why


def test_no_answer_is_away():
    with database_ask.once():
        assert database_ask.unread() == ""
        database_ask.missed(StoreUnavailable(reason="connect_failed"))
        assert database_ask.away() and database_ask.unread() == "away"


def _refuse(*_args, **_kwargs):
    raise StoreUnavailable("no", reason="connect_failed")


def test_a_failed_open_is_remembered(monkeypatch):
    monkeypatch.setattr(pool, "_open_store", _refuse)
    with database_ask.once():
        with pytest.raises(StoreUnavailable):
            pool.open_store("service")
        assert database_ask.away()


def test_a_failed_on_demand_connection_is_remembered(monkeypatch):
    connector = pool._OnDemandConnector(None, "helper", pool.PoolSpec(1, 1, 1, 1, 1))
    monkeypatch.setattr(connector, "_ensure_connected_locked", _refuse)
    with database_ask.once():
        with pytest.raises(StoreUnavailable):
            with connector.connection():
                pass
        assert database_ask.away()


def test_a_failed_owner_connection_is_remembered_and_not_tried_again(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from spoolwarden.enterprise.store.health import pg_checks
    tried = []  # one entry per connection attempt

    def connect(**_kwargs):
        tried.append(1)
        raise OSError("no answer")
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(pg_checks, "_owner_connect_kwargs", dict)
    monkeypatch.setattr(pool, "check_restore_pending_file", lambda *_a: None)
    with database_ask.once():
        for _ in range(2):
            with pytest.raises(StoreUnavailable):
                pg_checks._open_owner_conn()
        assert database_ask.away() and len(tried) == 1


def test_an_unfinished_restore_found_before_a_connection_is_remembered(monkeypatch):
    def pending(*_args):
        raise RestorePendingError()
    monkeypatch.setattr(dm, "guard_store", lambda *_a, **_kw: None)
    monkeypatch.setattr(pool, "check_restore_pending_file", pending)
    with database_ask.once():
        with pytest.raises(RestorePendingError):
            pool._check_before_connect()
        assert database_ask.unread() == "restore_incomplete"


def _scoped(seen):
    return lambda *_args: seen.append(database_ask._ASK.get()) or []


def test_the_overview_asks_once_in_a_scope(monkeypatch):
    asked, seen = [], []  # the scopes the question and the rows ran in
    monkeypatch.setattr(database_ask, "ask", lambda: asked.append(database_ask._ASK.get()))
    monkeypatch.setattr(status, "_collect", _scoped(seen))
    status.collect()
    assert seen[0] is not None and asked == seen


def test_the_report_asks_once_in_a_scope(monkeypatch):
    asked, seen = [], []  # the scopes the question and the report ran in
    monkeypatch.setattr(database_ask, "ask", lambda: asked.append(database_ask._ASK.get()))
    monkeypatch.setattr(report, "_build", _scoped(seen))
    report.build({})
    assert seen[0] is not None and asked == seen


def test_the_report_says_the_settings_are_unavailable(monkeypatch):
    def away():
        raise OSError("the settings do not read")
    monkeypatch.setattr(config, "load", away)
    text = report.build(journal_fn=lambda *_a: [])
    assert "## Settings\n(unavailable)\n" in text and "## Features on\ncould not be read\n" in text


@pytest.mark.parametrize("mode", [dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def test_every_mode_that_reads_rows_from_the_database_asks_first(mode, monkeypatch):
    asked = []  # the processes the question was put for
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(mode))
    monkeypatch.setattr("spoolwarden.events.sink.enterprise_log", lambda: True)
    monkeypatch.setattr(pool, "ask_database", asked.append)
    with database_ask.once() as held:
        database_ask.ask()
        assert len(asked) == 1 and held.answered and held.uses


class _Sink:
    """Takes the events of the outage; refuses them while `refusing`."""

    def __init__(self):
        self.states, self.refusing = [], False  # the data of each event taken; whether the next is refused

    def write(self, _kind, _subject, _actor, data, **_kwargs):
        if self.refusing:
            raise dm.DatastoreRefused("identity_mismatch")
        self.states.append(data["state"])

    def keep(self, kind, subject, actor, data, **_kwargs):
        self.write(kind, subject, actor, data)
        return True


def _asked(failed=False, answered=False, uses=True, mode=dm.ENTERPRISE_PG):
    held = database_ask.Ask()
    held.failed, held.answered, held.uses, held.mode = failed, answered, uses, mode
    held.clock = (datetime.now(timezone.utc), time.monotonic())
    return held


def test_a_refused_event_is_tried_again(monkeypatch):
    sink = _Sink()
    loop = watch.Loop(sink)
    sink.refusing = True
    loop._note_database(_asked(failed=True))
    sink.refusing = False
    loop._note_database(_asked(failed=True))
    sink.refusing = True
    loop._note_database(_asked(answered=True))
    sink.refusing = False
    loop._note_database(_asked(answered=True))
    loop._note_database(_asked(answered=True))
    assert sink.states == ["unreachable", "reachable"]


def test_reachable_is_said_only_after_an_answer_and_a_mode_without_the_database_says_why():
    sink = _Sink()
    loop = watch.Loop(sink)
    loop._note_database(_asked(failed=True))
    loop._note_database(_asked())                       # not answered: an unfinished restore
    loop._note_database(_asked(uses=None, mode=""))     # the mode could not be read
    assert sink.states == []
    loop._note_database(_asked(uses=False, mode=dm.HOME))
    assert sink.states == ["unreachable", "not used"]


def test_the_steps_that_compare_are_left_out_of_a_round_with_unread_rows(monkeypatch):
    monkeypatch.setattr(database_ask, "ask", lambda: database_ask.missed(StoreUnavailable(reason="connect_failed")))
    monkeypatch.setattr(watch, "check_disk", lambda *_a: pytest.fail("the disk was compared"))
    loop = watch.Loop(_Sink(), rows=lambda: pytest.fail("the Checks rows were read"), devices=lambda: [])
    loop._check_devices = loop._check_humidity = loop._prune = lambda: pytest.fail("a comparing step ran")
    loop.tick()


def test_the_outage_mark_outlives_the_watcher():
    sink = _Sink()
    watch.Loop(sink)._note_database(_asked(failed=True))
    watch.Loop(sink)._note_database(_asked(failed=True))
    watch.Loop(sink)._note_database(_asked(answered=True))
    watch.Loop(sink)._note_database(_asked(answered=True))
    assert sink.states == ["unreachable", "reachable"]
