"""Where events go while the Hub settings are lost on an installation that is not HOME.

Each is in the Enterprise log, or waits in the audit spool and arrives there once, with its own time. None goes to the
file store. Readable settings that turn Enterprise off keep the file store, and HOME stays as it was.
"""
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from fakes import serving
from spoolwarden import api, config, datastore_mode as dm, event_sink, events, helper as setup_helper
from spoolwarden.enterprise.auth.signin import factor_dispatch
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store import errors as store_errors
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.events import sink as routing
from spoolwarden.web import event_outbox as eo
from test_t02_endpoint_decisions import _listen
from test_t02_web_hub_e2e import _paired_unit, _until, _web_unit, prepared  # noqa: F401 - prepared is a fixture

pytestmark = pytest.mark.datastore_legacy_split  # the record of an installation that is not HOME
HUB = {"type": "hub", "id": "auth"}  # the subject of the events written here
LOSSES = ("missing", "no_modules", "damaged", "unreadable")  # what can have happened to config.xml
SETTINGS = {"placement": {"box_count": 2}, "modules": {"server": True, "enterprise": True}}  # the healthy settings


def _settings_files():
    """config.xml and the config.json it falls back on."""
    etc = config.paths().etc
    return etc / "config.xml", etc / "config.json"


def _lose(how):
    """Damage both settings files as `how` says."""
    if how == "no_modules":
        config.save({"placement": {"box_count": 2}})
        return
    for path in _settings_files():
        path.unlink()
        if how == "damaged":
            path.write_text("<config><modules>", encoding="utf-8")
        elif how == "unreadable":
            path.mkdir()    # opening it fails for every account, also for root


def _repair():
    for path in _settings_files():
        if path.is_dir():
            path.rmdir()
        path.unlink(missing_ok=True)
    config.save(SETTINGS)


def _months():
    return list(events.EventStore().root.glob("????-??.xml"))


def _cold():
    """As a process that has not read any settings yet."""
    routing._USE_PG_LAST.clear()


@pytest.fixture
def hub(tmp_path, monkeypatch, provision_audit_parent):
    """The Hub's sink on a LEGACY_SPLIT record with healthy settings and no reachable database."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir(exist_ok=True)
    if not os.environ.get("FK_ETC"):
        monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    provision_audit_parent()
    config.save(SETTINGS)
    monkeypatch.setattr(routing, "_USE_PG_LAST", [])
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    monkeypatch.setattr(audit_spool, "after_service_write", lambda: None)   # each test drains when it says so


@pytest.fixture
def log(pg_store, hub, pg_role_conn):
    """The Hub with its database; gives a reader of the Enterprise log: (id, kind, at) by id."""
    def rows(*kinds):
        with pg_role_conn("postgres", autocommit=True) as db:
            return db.execute("SELECT id, kind, at FROM audit.event WHERE kind = ANY(%s) ORDER BY id",
                              (list(kinds),)).fetchall()
    return rows


@pytest.fixture(params=["service", "root"])
def process(request, monkeypatch):
    """The Hub's account, and root: the command line, the helper's jobs."""
    if request.param == "root":
        monkeypatch.setattr(routing, "_is_root", lambda: True)
    return request.param


def _drained(source, count):
    """Drain `source` until `count` events went in; a database that has just started may refuse at first."""
    deadline = time.monotonic() + 30
    while True:
        try:
            assert audit_spool.drain(source=source) == (count, 0)
            return
        except store_errors.StoreUnavailable:
            assert time.monotonic() < deadline, "the database did not return"
            time.sleep(0.2)


@pytest.mark.parametrize("how", LOSSES)
def test_database_up_the_event_reaches_the_log_once(log, process, how):
    _lose(how)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert not _months(), "the event went to the file store"
    waiting = audit_spool.backlog_count(source=process)
    assert len(log("auth.logout")) + waiting == 1
    _repair()
    _drained(process, waiting)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert len(log("auth.logout")) == 2 and not _months() and not audit_spool.backlog_count()


@pytest.mark.parametrize("how", LOSSES)
def test_database_stopped_the_event_waits_and_keeps_its_time(log, process, pg_cluster, how):
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    _cold()
    _lose(how)
    when = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    pg_cluster.stop(mode="fast")
    try:
        event_sink.emit("auth.denied", HUB, {"method": "GET", "path": "/x"}, now=when)
        assert not _months() and audit_spool.backlog_count(source=process) == 1
    finally:
        pg_cluster.start()
    _repair()
    _drained(process, 1)
    _drained(process, 0)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    found = log("auth.logout", "auth.denied")
    assert [kind for _, kind, _ in found] == ["auth.logout", "auth.denied", "auth.logout"]
    assert found[1][2] == when and not _months()


@pytest.mark.parametrize("how", LOSSES)
def test_running_hub_keeps_the_log(log, how):
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    _lose(how)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert len(log("auth.logout")) == 2 and not _months() and not audit_spool.backlog_count()


@pytest.mark.parametrize("how", LOSSES)
def test_database_settings_lost_too(hub, process, how):
    """The record alone says that this is not HOME."""
    assert not (config.paths().etc / "enterprise" / "database.xml").exists()
    _lose(how)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert not _months()
    spool = audit_spool.spool_dir(process)
    assert sum('kind="auth.logout"' in p.read_text(encoding="utf-8") for p in spool.glob("2*.xml")) == 1


@pytest.mark.parametrize("how", LOSSES)
def test_a_helper_reply_event_waits_too(hub, how):
    """Without database.xml the helper hands its events back in its reply, and the Hub stores them."""
    _lose(how)
    reply = {"events": [{"kind": "auth.setup_code_used", "subject": {"type": "hub", "id": "setup_code"},
                         "data": {"op": "x", "ip": "192.0.2.1", "reason": "test"}, "actor": {"type": "page"}}]}
    assert setup_helper.store_reply_events(reply) == 1
    assert not _months() and audit_spool.backlog_count(source="service") == 1


@pytest.mark.parametrize("how", LOSSES)
def test_database_state_event_is_spooled(hub, how, caplog):
    _lose(how)
    factor_dispatch._spool_store_state(True, "stopped")
    assert "could not be spooled" not in caplog.text
    assert audit_spool.backlog_count() == 1


def test_database_state_event_is_not_spooled_with_enterprise_off(hub):
    config.save({**SETTINGS, "modules": {"server": True, "enterprise": False}})
    factor_dispatch._spool_store_state(True, "stopped")
    assert audit_spool.backlog_count() == 0


@pytest.mark.parametrize("fault", ["full", "not_writable"])
def test_spool_that_takes_nothing_is_reported_and_nothing_goes_elsewhere(hub, monkeypatch, caplog, fault):
    _lose("missing")
    if fault == "full":
        def no_space(*args, **kwargs):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(audit_spool, "_write_file_atomic", no_space)
    else:
        audit_spool.spool_dir("service").write_text("not a folder", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert event_sink.emit("auth.logout", HUB, {"surface": "setup"}) is None
    assert "event auth.logout could not be spooled" in caplog.text
    assert not _months() and audit_spool.backlog_count() == 0


@pytest.mark.parametrize("how", LOSSES)
def test_a_web_unit_started_meanwhile_delivers_once(log, prepared, tmp_path, how):  # noqa: F811
    _, sm, _, path, _ = prepared(True)
    config.save(SETTINGS)
    token_file = _paired_unit(tmp_path)
    app = api.create_app(sm=sm)
    _cold()
    _lose(how)
    sock = serving.bind()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    if how in ("damaged", "unreadable"):
        with pytest.raises((OSError, ValueError)):     # the unit does not start without settings it can read
            with _web_unit(sm, url, token_file):
                pass
        assert not _months()
        _repair()                   # the service manager starts it again
    with _listen(app, sock), _web_unit(sm, url, token_file):
        event_sink.emit("auth.denied", HUB, {"method": "GET", "path": "/web"})
        time.sleep(1)               # the sender's first try, while the settings are still lost
        _repair()
        _until(lambda: not eo.Outbox(path).pending(), "the event never left the web unit")
    assert len(log("auth.denied")) + audit_spool.backlog_count(source="service") == 1
    assert not _months() and not eo.Outbox(path).rejected.exists()


def test_a_hand_over_the_database_refuses_is_not_stored_twice(log, monkeypatch):
    """The web unit keeps the event and sends it again, so a spooled copy would be a second one."""
    item = {"kind": "auth.denied", "subject": HUB, "actor": {"type": "device", "id": "w", "name": "web unit"},
            "data": {"method": "GET", "path": "/web"}, "now": datetime.now(timezone.utc)}

    def away(*args, **kwargs):
        raise store_errors.StoreUnavailable("stopped")
    with monkeypatch.context() as outage:
        outage.setattr(events_repo, "append_via_api", away)
        with pytest.raises(store_errors.StoreUnavailable):
            events.write_many([item])
    events.write_many([item])
    audit_spool.drain(source="service")
    assert len(log("auth.denied")) == 1


@pytest.mark.parametrize("how", ["damaged", "unreadable"])
def test_a_hand_over_to_a_hub_that_never_read_its_settings(log, how):
    """A refusal as a bad event (400) would make the web unit set it aside for good."""
    _lose(how)
    events.write_many([{"kind": "auth.denied", "subject": HUB, "actor": {"type": "device", "id": "w", "name": "web unit"},
                        "data": {"method": "GET", "path": "/web"}, "now": datetime.now(timezone.utc)}])
    assert len(log("auth.denied")) == 1 and not _months()


def test_events_the_file_store_already_holds_stay_there(log):
    """Events an earlier release put there are not moved, changed or copied."""
    events.EventStore().write("auth.logout", HUB, "hub", {"surface": "setup"})
    month, = _months()
    before = month.read_bytes()
    _lose("missing")
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    _repair()
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert len(log("auth.logout")) == 2 and month.read_bytes() == before


@pytest.mark.parametrize("how", LOSSES)
def test_enterprise_turned_off_on_purpose_keeps_the_file_store(hub, how):
    config.save({**SETTINGS, "modules": {"server": True, "enterprise": False}})
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    _lose(how)                      # this process has seen the choice
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert events.EventStore().last_id() == 2 and audit_spool.backlog_count() == 0


@pytest.mark.parametrize("how", ["missing", "no_modules"])
def test_an_answer_given_as_home_is_not_kept(hub, monkeypatch, how):
    with monkeypatch.context() as earlier:
        earlier.setattr(dm, "read_mode", lambda: dm.ModeState(dm.HOME))
        config.save({**SETTINGS, "modules": {"server": True}})
        assert events._use_pg() is False
    _lose(how)
    assert events._use_pg() is True


@pytest.mark.parametrize("how", LOSSES)
def test_home_writes_its_file_store_as_before(hub, monkeypatch, how):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.HOME))
    _lose(how)
    event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert events.EventStore().last_id() == 1 and audit_spool.backlog_count() == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows does not use migration seals")
def test_a_sealed_file_store_takes_nothing(hub, monkeypatch):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.HOME))
    dm.seal_path(events.EventStore().root).write_text("cutover", encoding="utf-8")
    _lose("missing")
    with pytest.raises(dm.DatastoreRefused) as refused:
        event_sink.emit("auth.logout", HUB, {"surface": "setup"})
    assert refused.value.reason == "sealed_source" and not _months()
