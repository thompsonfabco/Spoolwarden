"""The database is away only when nothing answers, short settings mark what is made from them, a time that cannot be
true waits, and a lock is not "unreachable" (D673); no database.

Real states of a test server: at02/outage_cases.py."""
import threading
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden import database_ask, moved_store, status, watch
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import StoreBusy, StoreUnavailable

from test_w01_status_outage_r5 import _Server, _Sink, _failing, _loop, folders  # noqa: F401 - folders is a fixture


@pytest.fixture(autouse=True)
def no_leftovers(monkeypatch):
    monkeypatch.setattr(database_ask, "_CLOCK", [])
    monkeypatch.setattr(pool, "_POOLED_ASK", [])


def _refused(words):
    return StoreUnavailable(f"connection failed: FATAL:  {words}", reason="connect_failed")


def _waiting():
    return {row.key: row.text for row in status.waiting_rows()}


def test_a_pool_connection_that_answers_means_no_outage(monkeypatch):
    server, sink = _Server(monkeypatch), _Sink()
    server.down = _refused("could not write init file: No space left on device")
    monkeypatch.setattr(pool, "ask_pooled", lambda *_a: (True, None))
    loop = _loop(monkeypatch, sink, _failing([]))
    for _ in range(3):
        loop.tick()
    assert not sink.outage and sink.raised == {"a.other"}
    with database_ask.once():
        database_ask.ask()
        said = _waiting()["hub.database-refuses"]
    assert "could not write init file: No space left on device" in said, said


@pytest.mark.parametrize("words, spoke, away", [
    ("sorry, too many clients already", True, False),
    ("sorry, too many clients already", False, True),
    ("the database system is shutting down", True, True),
    ("", True, True)])      # no word from the server: nothing answered
def test_what_was_answered_in_the_round_counts_only_beside_a_refusal_of_the_server(monkeypatch, words, spoke, away):
    server = _Server(monkeypatch)
    server.down = _refused(words) if words else StoreUnavailable("timeout expired", reason="connect_failed")
    monkeypatch.setattr(pool, "ask_pooled", lambda *_a: (False, None))
    with database_ask.once() as held:
        held.answered = True     # up front it answered
        if spoke:
            database_ask.heard()
        database_ask.missed(StoreBusy())     # a read failed: the question is put
        assert database_ask.away() is away


class _Connector:
    """A pool's connection: it answers, or hangs until let go."""

    def __init__(self, hang=None):
        self.hang, self.asked = hang, 0  # the event a hung answer waits for; how often it was asked

    def ask(self, _limit):
        self.asked += 1
        if self.hang is not None:
            self.hang.wait(30)
        return datetime.now(timezone.utc)


class _Store:
    def __init__(self, connector):
        self._read_connector, self._write_connector = connector, None  # as a Store holds them


def test_a_pool_connection_that_hangs_is_waited_for_once(monkeypatch):
    assert pool.ask_pooled([_Store(_Connector())], 1.0)[0]
    let_go = threading.Event()
    hung = _Connector(let_go)
    try:
        assert pool.ask_pooled([_Store(hung)], 0.2) == (False, None)
        assert pool.ask_pooled([_Store(hung)], 0.2) == (False, None) and hung.asked == 1
    finally:
        let_go.set()


def test_short_settings_mark_what_is_made_from_them(monkeypatch):
    real, left = status.config.load, [1]  # one refused read: the full settings

    def unreachable(*args, **kwargs):
        if left:
            left.pop()
            raise moved_store.Unreachable("no")
        return real(*args, **kwargs)
    monkeypatch.setattr(status.config, "load", unreachable)
    row = status.Row(status.FAIL, "made from the settings", key="label-reader.not-installed")
    with database_ask.once():
        assert status.checks_settings()[1]
        assert getattr(list(status._marked([row], settings=True))[0], "unread", False)
        assert not getattr(list(status._marked([row]))[0], "unread", False)


_REAL = datetime  # the clock that is not patched
_NOW = {"1970": datetime(1970, 1, 2, tzinfo=timezone.utc), "1999": datetime(1999, 6, 1, tzinfo=timezone.utc),
        "+3": timedelta(days=3), "+400": timedelta(days=400)}  # a wrong clock: a date, or how far ahead


class _Taking(_Sink):
    """Keeps every time it was asked to keep or spool."""

    def __init__(self):
        super().__init__()
        self.tried: list = []  # the time of each attempt
        self.early = 0  # attempts made while this machine's clock was wrong
        self.shift = [timedelta()]  # the clock's, once `_clock` gives it

    def keep(self, *args, at, **kwargs):
        self.tried.append(at)
        self.early += bool(self.shift[0])
        return super().keep(*args, at=at, **kwargs)


def _clock(monkeypatch, sink):
    shift = sink.shift  # how far this machine's clock is off

    class Clock(_REAL):
        @classmethod
        def now(cls, tz=None):
            return _REAL.now(tz) + shift[0]

    monkeypatch.setattr(watch, "datetime", Clock)

    def set_to(wrong):
        value = _NOW.get(wrong, timedelta())
        shift[0] = value - _REAL.now(timezone.utc) if isinstance(value, _REAL) else value
    return set_to


# S the server stops, U it is up, T a round, w the clock goes wrong, r it is right, R the Hub restarts
_CLOCKS = {"start_away": "wSTTrTUTT", "start_up": "SwTUTrTT", "end": "STUwTTrTT", "end_restart": "STUwTRTrRTT",
           "both_restart": "SwTRTUTRrTT", "throughout": "wSTUTrTT", "cold": "RwSTTrTUTT", "cold_end": "STRwTUTrTT"}


@pytest.mark.parametrize("wrong", list(_NOW))
@pytest.mark.parametrize("steps", list(_CLOCKS))
def test_a_time_that_cannot_be_true_is_never_stored_or_spooled(monkeypatch, steps, wrong):
    server, sink = _Server(monkeypatch), _Taking()
    set_to = _clock(monkeypatch, sink)
    monkeypatch.setattr(pool, "ask_database", lambda _process: _answer(server))
    loop = _loop(monkeypatch, sink, _failing([]))
    began = _REAL.now(timezone.utc)
    for step in "T" + _CLOCKS[steps]:
        if step in "SU":
            server.down = _refused("") if step == "S" else None
        elif step == "T":
            loop.tick()
        elif step == "R":       # a new process: no answer of the database to go by
            database_ask._CLOCK.clear()
            loop = _loop(monkeypatch, sink, _failing([]))
        else:
            set_to(wrong if step == "w" else None)
    assert [state for state, _at in sink.outage] == ["unreachable", "reachable"], sink.outage
    assert all(began - timedelta(seconds=2) <= at <= _REAL.now(timezone.utc) + timedelta(seconds=2)
               for at in sink.tried), sink.tried
    assert not sink.early, "kept or spooled while the clock was wrong"
    assert not watch._outage_mark().exists()


def _answer(server):
    server.question(None)
    return _REAL.now(timezone.utc)


@pytest.mark.parametrize("kept", [False, True])
def test_an_event_with_no_answer_to_go_by_waits_for_the_clock(monkeypatch, kept):
    """A change of mode ends an outage without any answer of the database."""
    sink = _Taking()
    set_to = _clock(monkeypatch, sink)
    watch._write_mark({"id": "6f1c1f2e-0000-4000-8000-000000000002", "at": "2026-05-05T05:05:05Z", "kept": kept,
                       "closing": ""})
    loop = _loop(monkeypatch, sink, _failing([]))
    loop._outage = watch._read_mark()
    set_to("1970")
    loop._keep_end({"state": "reachable"}, "ok")
    assert not sink.tried and watch._outage_mark().exists()
    set_to(None)
    loop._keep_end({"state": "reachable"}, "ok")
    assert [at.year for at in sink.tried][-1] == datetime.now().year and loop._outage is None


def test_a_start_seen_under_a_wrong_clock_takes_the_database_s_time(monkeypatch):
    server, sink = _Server(monkeypatch), _Taking()
    set_to = _clock(monkeypatch, sink)
    said = _REAL.now(timezone.utc) - timedelta(minutes=10)     # what the database's clock says: told apart from ours
    monkeypatch.setattr(pool, "ask_database", lambda _process: _answer(server) - timedelta(minutes=10))
    loop = _loop(monkeypatch, sink, _failing([]))
    loop.tick()
    set_to("1970")
    server.down = _refused("")
    loop.tick()
    set_to(None)
    loop.tick()
    assert [state for state, _at in sink.outage] == ["unreachable"]
    assert abs(sink.tried[-1] - said) < timedelta(minutes=1), sink.tried


@pytest.mark.parametrize("at", ["1970-01-01T00:00:00Z", "2999-01-01T00:00:00Z"])
def test_a_noted_end_that_cannot_be_true_is_mended_and_tried_anew(monkeypatch, at):
    server, sink = _Server(monkeypatch), _Taking()
    watch._write_mark({"id": "6f1c1f2e-0000-4000-8000-000000000001", "at": "2026-05-05T05:05:05Z", "kept": True,
                       "closing": at})
    server.down = None
    _loop(monkeypatch, sink, _failing([])).tick()
    assert [state for state, _at in sink.outage] == ["reachable"] and sink.tried[-1].year == datetime.now().year
    assert not watch._outage_mark().exists()
