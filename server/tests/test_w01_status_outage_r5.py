"""One question decides whether the database is away (D661): each kind of failure over several rounds, the short
settings, the row that is made last, an impossible start time and the times of the outage events; no database.

Real states of a test server, the full disk and the missing file among them: at02/outage_cases.py."""
import contextlib
import logging
from uuid import uuid4

import pytest

from spoolwarden import cli, config, database_ask, datastore_mode as dm, events, moved_store, status, watch
from spoolwarden.core import maintenance
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import (RestorePendingError, RoleCheckError, SchemaIncompatibleError,
                                                 StoreBusy, StoreUnavailable)
from spoolwarden.inventory_client import InventoryError


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))


class _Server:
    """What the question meets: it answers, or raises `down`."""

    def __init__(self, monkeypatch):
        self.down = None  # the error a new connection gets, None while the server answers
        self.asked = 0  # how many questions have been put
        monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
        monkeypatch.setattr("spoolwarden.events.sink.enterprise_log", lambda: True)
        monkeypatch.setattr(pool, "ask_database", self.question)

    def question(self, _process):
        self.asked += 1
        if self.down is not None:
            raise self.down


class _Sink:
    """The raised check keys and the outage events, in memory."""

    def __init__(self):
        self.raised: set = set()  # keys of the raised checks
        self.outage: list = []  # (state, at) of each outage event kept
        self.room, self.refuses = True, ()  # whether an event can be kept; states that are never kept

    def conditions(self):
        return [{"condition": {"key": f"check:{key}"}, "subject": {}} for key in sorted(self.raised)]

    def write(self, kind, _subject, _actor, data, **kwargs):
        if kind == "check.failed":
            self.raised.add(kwargs["key"])
        else:
            self.raised.discard(kwargs.get("key") or data["key"].partition(":")[2])

    def keep(self, _kind, _subject, _actor, data, *, at, **_kwargs):
        if not self.room or data["state"] in self.refuses:
            return False
        self.outage.append((data["state"], at.strftime("%Y-%m-%dT%H:%M:%SZ")))
        return True


def _loop(monkeypatch, sink, rows):
    loop = watch.Loop(sink, rows=rows, devices=lambda: [])
    loop._check_devices = loop._check_humidity = loop._prune = lambda: None
    monkeypatch.setattr(watch, "check_disk", lambda *_a: None)
    return loop


def _failing(error):
    """The Checks rows: one that reads `error` when there is one, and an unrelated one that needs a look."""
    def rows():
        def held():
            if error:
                database_ask.missed(error[0])
            yield status.Row(status.OK, "held", key="a.held")

        def other():
            yield status.Row(status.FAIL, "unrelated", key="a.other")
        return [*status._marked(held()), *status._marked(other())]
    return rows


def _lost():
    return StoreUnavailable("no", reason="connect_failed")


# kind of failure -> (what the read gets, the word said of it)
_THERE = {
    "pool full": (StoreBusy(), "busy"),
    "pool timeout": (StoreUnavailable(reason="PoolTimeout"), "PoolTimeout"),
    "lock held": (StoreUnavailable(reason="55P03"), "session holds"),
    "statement limit": (StoreUnavailable(reason="57014"), "too long"),
    "database disk full": (StoreUnavailable(reason="53100"), "disk is full (53100)"),
    "table file gone": (StoreUnavailable(reason="58P01"), "file is missing (58P01)"),
    "file unreadable": (StoreUnavailable(reason="58030"), "cannot be read (58030)"),
    "one session ended": (StoreUnavailable(reason="57P01"), "57P01"),
    "one connection lost": (_lost(), "one connection"),
}


@pytest.mark.parametrize("kind", list(_THERE))
def test_a_database_that_answers_hides_only_the_row_it_hit(monkeypatch, caplog, kind):
    error, word = _THERE[kind]
    server, sink, held = _Server(monkeypatch), _Sink(), [error]
    loop = _loop(monkeypatch, sink, _failing(held))
    with caplog.at_level(logging.WARNING, logger=watch.log.name):
        for round_ in range(1, 4):
            sink.raised.clear()     # the unrelated check fails anew in every round
            loop.tick()
            assert sink.raised == {"a.other"} and not sink.outage, round_
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("alerts wait")]
    assert len(said) == 1 and "a.held" in said[0] and word in said[0], said
    assert server.asked == (3 if kind in ("lock held", "statement limit") else 6)   # up front, and once after


@pytest.mark.parametrize("reason", ["connect_failed", "57P03", "53300"])
def test_a_server_that_does_not_take_the_question_is_away(monkeypatch, reason):
    """Stopped, starting, refusing or frozen: the up-front question fails and nothing more is asked."""
    server, sink = _Server(monkeypatch), _Sink()
    server.down = StoreUnavailable("no", reason=reason)
    loop = _loop(monkeypatch, sink, _failing([]))
    for _ in range(3):
        loop.tick()
    assert [state for state, _at in sink.outage] == ["unreachable"] and not sink.raised and server.asked == 3
    server.down = None
    loop.tick()
    assert [state for state, _at in sink.outage] == ["unreachable", "reachable"] and sink.raised == {"a.other"}


def test_a_server_that_goes_in_mid_round_is_asked_once_more_and_is_away(monkeypatch):
    server, sink = _Server(monkeypatch), _Sink()

    def rows():
        server.down = _lost()
        database_ask.missed(StoreUnavailable(reason="OperationalError"))
        database_ask.missed(StoreUnavailable(reason="OperationalError"))
        return [status.Row(status.FAIL, "unrelated", key="a.other")]
    _loop(monkeypatch, sink, rows).tick()
    assert server.asked == 2 and [state for state, _at in sink.outage] == ["unreachable"] and not sink.raised


@pytest.mark.parametrize("error, word", [(RestorePendingError(), "restore"), (SchemaIncompatibleError("new"), "schema"),
                                         (RoleCheckError("role", check="superuser"), "superuser"),
                                         (StoreUnavailable(reason="policy_missing"), "policy_missing")])
def test_an_answer_about_the_whole_database_silences_the_round_and_is_no_outage(monkeypatch, caplog, error, word):
    server, sink = _Server(monkeypatch), _Sink()
    server.down = error
    loop = _loop(monkeypatch, sink, _failing([]))
    with caplog.at_level(logging.WARNING, logger=watch.log.name):
        for _ in range(3):
            loop.tick()
    assert not sink.raised and not sink.outage
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("alerts wait")]
    assert len(said) == 1 and word in said[0], said


def test_the_short_settings_carry_every_field_the_full_ones_do(monkeypatch):
    full = config.load()
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))

    def held():
        raise moved_store.Unreachable("no", reason="55P03")
    monkeypatch.setattr(config, "load", held)
    short, away = status.checks_settings()
    assert away and set(full) - set(short) <= {"server_name"}
    for key, value in full.items():
        if isinstance(value, dict):
            assert set(value) <= set(short[key]), key


def test_the_short_settings_keep_the_daily_read_limit():
    config._keep_start_copy(config.paths().state, {**config.load(), "reads_per_day": 7})
    assert config._last_known(config.paths().state)["reads_per_day"] == 7


def test_the_row_that_alerts_wait_is_made_last(monkeypatch):
    def unread(_cfg):
        database_ask.missed(StoreUnavailable(reason="55P03"))
        return []
    monkeypatch.setattr(maintenance, "health_rows", unread)
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status, "inventory_rows", lambda *_a: iter(()))
    monkeypatch.setattr(database_ask, "ask", lambda: None)
    found = status.collect(config.load())
    assert [r.key for r in found].count("hub.alerts-waiting") == 1 and found[-1].key == "hub.alerts-waiting"


def _mark(at):
    watch._write_mark({"id": str(uuid4()), "at": at, "kept": False, "closing": ""})


def _note(loop, *, away):
    held = database_ask.Ask()
    held.failed, held.answered, held.uses = away, not away, True
    loop._note_database(held)


@pytest.mark.parametrize("at", ["1970-01-01T00:00:00Z", "2999-01-01T00:00:00Z"])
def test_an_impossible_start_time_is_replaced_and_said_once(monkeypatch, caplog, at):
    monkeypatch.setattr(watch, "_now", lambda: "2026-05-05T05:05:05Z")
    sink = _Sink()
    sink.room = False
    _mark(at)
    loop = watch.Loop(sink)
    with caplog.at_level(logging.WARNING, logger=watch.log.name):
        for _ in range(3):
            _note(loop, away=False)
        sink.room = True
        _note(loop, away=False)
    assert sink.outage == [("unreachable", "2026-05-05T05:05:05Z"), ("reachable", "2026-05-05T05:05:05Z")]
    assert len([r for r in caplog.records if "cannot be true" in r.getMessage()]) == 1


def _clock(monkeypatch):
    times = iter(f"2026-05-05T05:00:{n:02d}Z" for n in range(60))  # one second on at each reading
    now = ["2026-05-05T05:00:00Z"]  # the time the watcher reads until the next `tick`
    monkeypatch.setattr(watch, "_now", lambda: now[0])
    return lambda: now.__setitem__(0, next(times)) or now[0]


def test_the_events_carry_the_time_each_change_was_first_seen(monkeypatch):
    tick, sink = _clock(monkeypatch), _Sink()
    loop = watch.Loop(sink)
    sink.room = False
    began = tick()
    _note(loop, away=True)
    tick()
    _note(loop, away=True)
    sink.room, sink.refuses = True, ("reachable",)
    tick()
    _note(loop, away=False)     # the end is tried and not kept
    tick()
    _note(loop, away=True)      # away again: that end did not happen
    ended = tick()
    _note(loop, away=False)
    sink.refuses = ()
    tick()
    _note(loop, away=False)
    assert sink.outage == [("unreachable", began), ("reachable", ended)]


def test_no_end_is_written_without_a_kept_start():
    sink = _Sink()
    sink.refuses = ("unreachable",)
    loop = watch.Loop(sink)
    _note(loop, away=True)
    for _ in range(3):
        _note(loop, away=False)
    assert not sink.outage


@pytest.mark.parametrize("room", [True, False])
def test_an_unplaced_event_says_whether_it_waits_in_the_spool(monkeypatch, room):
    from spoolwarden.enterprise.store import audit_spool

    def spool(**_kwargs):
        if not room:
            raise OSError("full")
    monkeypatch.setattr(audit_spool, "spool_event", spool)
    assert events.spool_unplaced("enterprise.db_state", {"type": "hub"}, {"type": "hub"},
                                 {"state": "unreachable"}) is room


@pytest.mark.parametrize("error", [InventoryError("no answer"), InventoryError("down", status=503)])
def test_an_inventory_service_that_is_down_is_named(error):
    with contextlib.suppress(Exception), database_ask.once():
        reason, fix, kind = status._why_unknown(error)
    assert "inventory service" in reason and "inventory service" in fix and kind is status.Row
