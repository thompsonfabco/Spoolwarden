"""An outage event that was not kept, the mark of an open outage, rows held one by one, and what is said of them; no
database. The same against a real cluster and a really full disk: at02/outage_cases.py."""
import errno
import logging
import os
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden import cli, config, database_ask, datastore_mode as dm, event_sink, events, moved_store, status, watch
from spoolwarden.backup import policy
from spoolwarden.enterprise.store import audit_spool, pool
from spoolwarden.enterprise.store.errors import StoreBusy, StoreUnavailable
from spoolwarden.profiles import statexml


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))


def _asked(failed=False, answered=False, uses=True, mode=dm.ENTERPRISE_PG):
    held = database_ask.Ask()
    held.failed, held.answered, held.uses, held.mode = failed, answered, uses, mode
    return held


class _Store:
    """A sink that keeps one event per id, as the store does; `room` false is a full disk."""

    def __init__(self):
        self.kept: dict = {}  # event id -> the state it says
        self.room = True  # whether an event can be kept

    def keep(self, _kind, _subject, _actor, data, *, event_id, **_kwargs):
        if self.room:
            self.kept.setdefault(event_id, data["state"])
        return self.room


def _away(loop):
    loop._note_database(_asked(failed=True))


def _back(loop):
    loop._note_database(_asked(answered=True))


@pytest.mark.parametrize("full", ["start", "end", "both"])
def test_an_event_that_was_not_kept_is_tried_again(full):
    sink = _Store()
    loop = watch.Loop(sink)
    sink.room = full == "end"
    _away(loop)
    _away(loop)
    sink.room = full == "start"
    _back(loop)
    _back(loop)
    sink.room = True
    _back(loop)
    _back(loop)
    assert list(sink.kept.values()) == ["unreachable", "reachable"]
    assert not watch._outage_mark().exists()


def _spool_files():
    directory = audit_spool.spool_dir("service")
    return list(directory.glob("2*.xml")) if directory.is_dir() else []


@pytest.mark.parametrize("room", [True, False])
def test_the_real_sink_says_whether_the_event_is_kept(monkeypatch, room):
    def away():
        raise StoreUnavailable("no", reason="connect_failed")

    def full(**_kwargs):
        raise OSError(errno.ENOSPC, "no space left")
    (config.paths().state / "enterprise").mkdir()      # an installed Hub has it
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(events.PgEventStore, "_store", staticmethod(away))
    if not room:
        monkeypatch.setattr(audit_spool, "spool_event", full)
    sink = event_sink.StoreSink(events.PgEventStore())
    loop = watch.Loop(sink)
    _away(loop)
    _away(loop)
    assert loop._outage["kept"] is room
    assert len(_spool_files()) == int(room)


def test_the_same_event_waits_in_the_spool_once(monkeypatch):
    def away():
        raise StoreUnavailable("no", reason="connect_failed")
    (config.paths().state / "enterprise").mkdir()      # an installed Hub has it
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(events.PgEventStore, "_store", staticmethod(away))
    loop = watch.Loop(event_sink.StoreSink(events.PgEventStore()))
    _away(loop)
    (first,) = _spool_files()
    written = first.read_bytes()
    loop._outage["kept"] = False       # killed before the mark said the event is kept
    _away(loop)
    assert _spool_files() == [first] and first.read_bytes() == written     # written again it would break the chain


class _Killed(BaseException):
    """The Hub process ends here: nothing in the watcher catches it."""


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("number", range(1, 7))
def test_a_kill_at_any_point_leaves_one_start_and_one_end(monkeypatch, number, side):
    sink, made = _Store(), []  # one entry per write of the mark or of an event

    def wrap(real):
        def run(*args, **kwargs):
            made.append(1)
            if len(made) == number and side == "before":
                raise _Killed()
            out = real(*args, **kwargs)
            if len(made) == number and side == "after":
                raise _Killed()
            return out
        return run
    with monkeypatch.context() as patch:
        patch.setattr(watch, "_write_mark", wrap(watch._write_mark))
        patch.setattr(sink, "keep", wrap(sink.keep))
        try:
            loop = watch.Loop(sink)
            _away(loop)
            _back(loop)
        except _Killed:
            pass
        assert len(made) >= number
    loop = watch.Loop(sink)
    _back(loop)
    _back(loop)
    nothing_left = (number, side) == (1, "before")      # ended before anything was on disk
    assert sorted(sink.kept.values()) == ([] if nothing_left else ["reachable", "unreachable"])
    assert not watch._outage_mark().exists()


@pytest.mark.parametrize("left", ["empty", "damaged", "other_xml", "link", "dangling_link", "hard_link", "folder",
                                  "link_to_a_mark", "hard_link_of_a_mark"])
def test_a_left_over_mark_writes_no_lone_end(left, tmp_path):
    mark, other = watch._outage_mark(), tmp_path / "other"
    if left in ("empty", "damaged", "other_xml"):
        mark.write_text({"empty": "", "damaged": "<database-away", "other_xml": "<x/>"}[left], encoding="utf-8")
    elif left == "folder":
        mark.mkdir()
    elif left.endswith("a_mark"):     # a good note, but not by a file of its own
        text = statexml.dumps(watch.OUTAGE_MARK, {"id": str(uuid4()), "at": "2026-01-02T03:04:05Z", "kept": True,
                                                  "closing": ""})
        other.write_bytes(text)
        try:
            os.link(other, mark) if left.startswith("hard") else mark.symlink_to(other)
        except OSError:
            pytest.skip("no links here")
    elif left == "hard_link":
        other.write_text("kept", encoding="utf-8")
        os.link(other, mark)
    else:
        if left == "link":
            other.write_text("kept", encoding="utf-8")
        try:
            mark.symlink_to(other)
        except OSError:
            pytest.skip("no symbolic links here")
    sink = _Store()
    loop = watch.Loop(sink)
    _back(loop)
    assert not sink.kept
    assert other.exists() == (left in ("link", "hard_link", "link_to_a_mark", "hard_link_of_a_mark"))
    if other.exists() and not left.endswith("a_mark"):
        assert other.read_text(encoding="utf-8") == "kept"
    _away(loop)
    _back(loop)
    assert sorted(sink.kept.values()) == ["reachable", "unreachable"]


def test_ten_outages_are_ten_starts_and_ten_ends():
    sink = _Store()
    loop = watch.Loop(sink)
    for _ in range(10):
        _away(loop)
        _away(loop)
        _back(loop)
        _back(loop)
    assert list(sink.kept.values()) == ["unreachable", "reachable"] * 10


def test_the_mark_is_not_backed_up():
    for name in ("database-away", ".database-away.ab12.tmp"):
        assert policy._excluded("var/lib/filament-kit", name), name


class _Raised:
    """A sink with these check keys raised; records what is written."""

    def __init__(self, *keys):
        self.keys, self.written = keys, []  # the raised keys; (kind, key) of each event

    def conditions(self):
        return [{"condition": {"key": f"check:{key}"}} for key in self.keys]

    def write(self, kind, _subject, _actor, data, **kwargs):
        self.written.append((kind, kwargs.get("key") or data.get("key")))


def test_only_the_rows_that_were_not_read_are_left_alone():
    def source():
        yield status.Row(status.FAIL, "read", key="a.read")
        database_ask.missed(StoreUnavailable(reason="55P03"))
        yield status.Row(status.FAIL, "not read", key="a.unread")
        yield status.Row(status.OK, "read after it", key="a.after")
    sink = _Raised("a.after", "a.gone")
    with database_ask.once():
        database_ask.step()
        left = watch.check_rows(sink, status._marked(source()))
        assert not database_ask.whole()
    assert sink.written == [("check.failed", "a.read"), ("check.ok", "a.after")]
    assert left == {"a.unread", "a.gone"}


def test_the_wait_is_logged_once_at_each_end(monkeypatch, caplog):
    locked = [True]  # whether one row cannot be read

    def rows():
        def source():
            if locked:
                database_ask.missed(StoreUnavailable(reason="55P03"))
            yield status.Row(status.OK, "one", key="a.one")
        return list(status._marked(source()))
    monkeypatch.setattr(database_ask, "ask", lambda: None)
    loop = watch.Loop(_Raised(), rows=rows, devices=lambda: [])
    loop._check_devices = loop._check_humidity = loop._prune = lambda: None
    monkeypatch.setattr(watch, "check_disk", lambda *_a: None)
    with caplog.at_level(logging.WARNING, logger=watch.log.name):
        loop.tick()
        loop.tick()
        locked.clear()
        loop.tick()
        loop.tick()
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("alerts ")]
    assert len(said) == 2 and said[0].startswith("alerts wait: a.one ") and said[1].endswith("a.one"), said


def test_a_read_that_no_row_shows_still_says_that_alerts_wait():
    with database_ask.once():
        database_ask.step()
        database_ask.missed(StoreUnavailable(reason="55P03"))
        assert watch.check_rows(_Raised(), []) == {"part of the Checks"}


def test_a_device_warning_that_was_not_read_is_a_row(monkeypatch):
    def unread(**_kwargs):
        database_ask.missed(StoreUnavailable(reason="55P03"))
    monkeypatch.setattr(status, "device_warning", unread)
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status, "inventory_rows", lambda *_a: iter(()))
    with database_ask.once():
        found = list(status.rows(config.load(), live_key=False))
    (row,) = [r for r in found if r.key == "devices.out-of-date"]
    assert isinstance(row, status.UnreadRow) and row.state == status.INFO
    assert any(r.key == "hub.alerts-waiting" for r in found)


@pytest.mark.parametrize("reason, word", [("restore_incomplete", "restore"), ("pool_exhausted", "busy"),
                                          ("schema_incompatible", "schema")])
def test_a_count_not_given_says_why(monkeypatch, reason, word):
    from spoolwarden.inventory import outbox, save_intent

    def refused():
        raise moved_store.Unreachable("no", reason=reason)
    monkeypatch.setattr(outbox, "not_sent_count", refused)
    monkeypatch.setattr(save_intent, "left_over", refused)
    for row in (*status.not_sent_rows(), *status.station_save_rows()):
        said = f"{row.text} {row.fix}".lower()
        assert word in said and "did not answer" not in said and isinstance(row, status.UnreadRow), said


@pytest.mark.parametrize("reason", ["connect_failed", "restore_incomplete", "pool_exhausted", "schema_incompatible"])
def test_a_command_says_start_postgresql_only_when_it_does_not_answer(capsys, reason):
    cli._database_unreachable(moved_store.Unreachable("no", reason=reason))
    said = " ".join(capsys.readouterr())
    assert ("start PostgreSQL" in said) == (reason == "connect_failed"), said


def test_a_key_that_was_not_read_says_why(monkeypatch):
    from spoolwarden.cli import context

    def refused():
        raise moved_store.Unreachable("no", reason="pool_exhausted")
    monkeypatch.setattr(context, "_key_in_database", lambda: True)
    monkeypatch.setattr(context, "key_stored", refused)
    with database_ask.once():
        database_ask.missed(StoreUnavailable(reason="pool_exhausted"))
        (row,) = status._key_check(None, False)
    assert isinstance(row, status.UnreadRow) and "busy" in f"{row.text} {row.fix}".lower(), row


def _connector(monkeypatch):
    connector = pool._OnDemandConnector(None, "helper", pool.PoolSpec(1, 1, 1, 1, 1))
    monkeypatch.setattr(connector, "_ensure_connected_locked", lambda: SimpleNamespace(closed=False, close=lambda: None))
    return connector


def test_a_busy_on_demand_connection_is_remembered(monkeypatch):
    connector = _connector(monkeypatch)
    held, done = threading.Event(), threading.Event()

    def hold():
        with connector.connection():
            held.set()
            done.wait(30)
    other = threading.Thread(target=hold, daemon=True)
    other.start()
    assert held.wait(10)
    try:
        with database_ask.once():
            with pytest.raises(StoreBusy):
                with connector.connection():
                    pass
            assert database_ask.unread() == "pool_exhausted"
    finally:
        done.set()
        other.join(10)


def test_an_error_inside_an_on_demand_connection_is_remembered(monkeypatch):
    connector = _connector(monkeypatch)
    with database_ask.once():
        with pytest.raises(StoreUnavailable):
            with connector.connection():
                raise StoreUnavailable("no", reason="connect_failed")
        assert database_ask.away()
