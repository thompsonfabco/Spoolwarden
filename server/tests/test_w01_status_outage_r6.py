"""Away or not, and the times of an outage (D697), with what stays of D673: short settings mark what is made from
them; no database.

Real states of a test server: at02/outage_cases.py."""
import errno
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden import backup_io, database_ask, elapsed, moved_store, status, watch
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import StoreBusy, StoreUnavailable

from test_w01_status_outage_r5 import _Server, _Sink, _failing, _loop, folders  # noqa: F401 - folders is a fixture


def _refused(words):
    return StoreUnavailable(f"connection failed: FATAL:  {words}", reason="connect_failed")


def _silent():
    return StoreUnavailable("connection timeout expired", reason="connect_failed")


# the server's words or None for none, seconds since its last answer or None -> away
_AWAY = {"login refused": ("no pg_hba.conf entry for host", None, False),
         "slots taken": ("sorry, too many clients already", None, False),
         "starting": ("the database system is starting up", None, True),
         "stopping": ("the database system is shutting down", None, True),
         "stopping, just answered": ("the database system is shutting down", 1.0, False),
         "silence": (None, None, True),
         "silence, just answered": (None, 1.0, False),
         "silence, answered 16 s ago": (None, database_ask.HEARD_WITHIN + 1, True)}


@pytest.mark.parametrize("case", list(_AWAY))
def test_away_is_no_word_of_the_server_and_no_answer_lately(monkeypatch, case):
    words, ago, away = _AWAY[case]
    server, sink = _Server(monkeypatch), _Sink()
    server.down = _silent() if words is None else _refused(words)
    loop = _loop(monkeypatch, sink, _failing([]))     # no pool at all
    for _ in range(2):
        if ago is not None:
            database_ask._HEARD[:] = [time.monotonic() - ago]
        loop.tick()
    assert watch._outage_mark().exists() is (away or bool(words and "the database system is" not in words)) and not sink.outage
    refused = words is not None and "the database system is" not in words
    # nothing is read from a server that is away, nor from one that refuses the login with no pool to ask (D721)
    assert sink.raised == (set() if away or refused else {"a.other"})
    with database_ask.once():
        database_ask.ask()
        said = [row.text for row in status.waiting_rows() if row.key == "hub.database-refuses"]
    assert (words in said[0]) if refused else not said, said


class _Connector:
    """A pool's connection: it answers after `takes` seconds; `full` none is free; `hang` until let go."""

    def __init__(self, takes=0.0, full=False, hang=None):
        self.takes, self.full, self.hang = takes, full, hang  # seconds; no free one; the event a hung answer waits for
        self.asked = 0  # how often it was asked

    def ask(self, limit):
        self.asked += 1
        if self.full:
            time.sleep(limit)
            raise StoreBusy()
        if self.hang is not None:
            self.hang.wait(30)
        time.sleep(self.takes)
        return datetime.now(timezone.utc)


class _Store:
    def __init__(self, read, write=None):
        self._read_connector, self._write_connector = read, write  # as a Store holds them


def test_who_comes_while_a_question_runs_gets_its_answer():
    """Two pages beside the watcher."""
    connector, got = _Connector(takes=0.5), []
    callers = [threading.Thread(target=lambda: got.append(pool.ask_pooled([_Store(connector)], 5.0)))
               for _ in range(3)]
    for one in callers:
        one.start()
    for one in callers:
        one.join(10)
    assert len(got) == 3 and all(got) and connector.asked == 1, (got, connector.asked)


@pytest.mark.parametrize("full", ["read", "write", "both"])
def test_a_pool_in_full_use_does_not_hide_the_other(full):
    read, write = _Connector(full=full in ("read", "both")), _Connector(full=full in ("write", "both"))
    began = time.monotonic()
    found = pool.ask_pooled([_Store(read, write)], 1.0)
    took = time.monotonic() - began
    assert (found is None) if full == "both" else (found is not None and took < 0.8), (found, took)


def test_a_connection_that_hangs_holds_back_no_other_and_no_later_question():
    let_go = threading.Event()
    hung, fine = _Connector(hang=let_go), _Connector()
    try:
        for _ in range(3):
            assert pool.ask_pooled([_Store(hung, fine)], 1.0) is not None
        assert hung.asked == 1 and fine.asked == 3
    finally:
        let_go.set()


def test_an_answer_of_a_pool_counts_as_heard():
    assert not database_ask._HEARD
    pool.ask_pooled([_Store(_Connector())], 1.0)
    assert database_ask._HEARD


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


class _Times(_Sink):
    """Keeps the times of the outage events as moments."""

    def keep(self, _kind, _subject, _actor, data, *, at, **_kwargs):
        self.outage.append((data["state"], at))
        return True


class _World:
    """The true time runs as `ran` says; the database's clock and the Hub's may each be off it."""

    def __init__(self, monkeypatch):
        self.true = datetime.now(timezone.utc).replace(microsecond=0)  # when the test begins
        self.ran = 0.0  # seconds since then, on the clock no setting moves
        self.db = self.wall = timedelta()  # how far the two clocks are off
        self.boot = "one"  # the id of this boot
        self.sink, self.monkeypatch = _Times(), monkeypatch
        self.server = _Server(monkeypatch)
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return world.true + timedelta(seconds=world.ran) + world.wall

        def question(process):
            self.server.question(process)
            return self.true + timedelta(seconds=self.ran) + self.db
        monkeypatch.setattr(watch, "datetime", Clock)
        monkeypatch.setattr(watch, "_boot", lambda: self.boot)
        monkeypatch.setattr(elapsed, "seconds", lambda: self.ran)
        monkeypatch.setattr(pool, "ask_database", question)
        self.restart()

    def restart(self):
        database_ask._LAST.clear()
        self.loop = _loop(self.monkeypatch, self.sink, _failing([]))

    def round(self, *, down=False, later=0.0):
        self.ran += later
        self.server.down = _silent() if down else None
        self.loop.tick()

    def stored(self):
        """The states and, in seconds after the test began, their times."""
        return [(state, round((at - self.true).total_seconds())) for state, at in self.sink.outage]


def _is_an_hour(stored, start=600, end=4200):
    assert [state for state, _at in stored] == ["unreachable", "reachable"], stored
    assert abs(stored[0][1] - start) <= 3 and abs(stored[1][1] - end) <= 3, stored


# a wrong clock: how far off it is
_WRONG = {"-400d": timedelta(days=-400), "-3d": timedelta(days=-3), "-2h": timedelta(hours=-2),
          "+2h": timedelta(hours=2), "+3d": timedelta(days=3)}


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("when", ["start", "end", "both"])
@pytest.mark.parametrize("wrong", list(_WRONG))
def test_a_wrong_clock_of_the_hub_moves_no_time(monkeypatch, wrong, when, restart):
    world = _World(monkeypatch)
    world.round()
    world.wall = _WRONG[wrong] if when != "end" else timedelta()
    world.round(down=True, later=600)
    if restart:
        world.restart()
    world.wall = _WRONG[wrong] if when != "start" else timedelta()
    world.round(down=True, later=1800)
    assert not world.sink.outage, "written while away"
    world.round(later=1800)
    _is_an_hour(world.stored())
    assert not watch._outage_mark().exists()


@pytest.mark.parametrize("wrong", ["-400d", "+3d"])
def test_a_clock_of_the_database_set_right_leaves_no_trace(monkeypatch, wrong):
    """Both on one machine: wrong before and at the start, right when the database is back."""
    world = _World(monkeypatch)
    world.db = world.wall = _WRONG[wrong]
    world.round()
    world.round(down=True, later=600)
    world.db = world.wall = timedelta()
    world.round(later=3600)
    _is_an_hour(world.stored())


# the wall clock at the start -> the start stored after a reboot, in seconds after the test began (the last answer: 0)
_REBOOTED = {"right": (timedelta(), 600), "behind": (timedelta(days=-400), 0), "ahead": (timedelta(days=400), 4200)}


@pytest.mark.parametrize("case", list(_REBOOTED))
def test_after_a_reboot_the_wall_clock_counts_between_the_last_answer_and_the_end(monkeypatch, case):
    wrong, start = _REBOOTED[case]
    world = _World(monkeypatch)
    world.round()
    world.wall = wrong
    world.round(down=True, later=600)
    world.boot, world.wall = "two", timedelta()
    world.restart()
    world.round(later=3600)
    _is_an_hour(world.stored(), start=start)


@pytest.mark.parametrize("note", ["folder", "link", "not_writable", "disk_full", "unwritable_value"])
def test_a_note_that_cannot_be_kept_stops_no_end(monkeypatch, caplog, tmp_path, note):
    mark, sink, server = watch._outage_mark(), _Sink(), _Server(monkeypatch)
    loop = _loop(monkeypatch, sink, _failing([]))

    def refused(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "no space left") if note == "disk_full" else ValueError("no")
    if note == "folder":
        (mark / "held").mkdir(parents=True)
    elif note == "link":
        try:
            mark.symlink_to(tmp_path / "other")
        except OSError:
            pytest.skip("no symbolic links here")
    elif note == "not_writable":
        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            pytest.skip("permissions do not stop this user")
        monkeypatch.setattr(backup_io, "write_atomic", _in_a_closed_folder(backup_io.write_atomic, mark.parent))
    else:
        monkeypatch.setattr(backup_io, "write_atomic", refused)
    with caplog.at_level(logging.WARNING, logger=watch.log.name):
        server.down = _silent()
        loop.tick()
        server.down = None
        loop.tick()
    assert [state for state, _at in sink.outage] == ["unreachable", "reachable"]
    said = [r for r in caplog.records if r.getMessage().startswith("the note of the open database outage")]
    assert not any(r.exc_info for r in said) and (said or note in ("folder", "link")), caplog.text


def _in_a_closed_folder(real, folder):
    def write(*args, **kwargs):
        was = folder.stat().st_mode
        folder.chmod(0o500)
        try:
            return real(*args, **kwargs)
        finally:
            folder.chmod(was)
    return write
