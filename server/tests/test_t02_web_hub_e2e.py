"""P7. The web unit's own start (app factory and lifespan) hands a spool move to the real Hub over a loopback listener.

The sink and the sender are the ones the lifespan installs. The Hub is a real app on a real socket and the move is a
POST to the unit's intake route. Simulated: the unit runs in this process under TestClient (no uvicorn, no TLS pin).
"""
from contextlib import contextmanager
import logging
import threading
import time

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, datastore_mode as dm, event_sink, pairing
from spoolwarden.web import app as web_app, event_outbox as eo, slots
from fakes import serving
from test_t02_endpoint_decisions import _listen
from test_t02_sink_recovery import MOVE, _prepare, _read, _writer

BACKENDS = [pytest.param(False, id="home")]  # PostgreSQL has its own file, whose tests read another datastore record
ORIGIN = "https://mcp.example.test"  # the unit's public name
TARGET = "Storage box 01"  # a location the Hub's placement rules accept for the move


@pytest.fixture
def prepared(tmp_path, monkeypatch, spoolman_url):
    """Sets up the Hub's event store of one backend, with a spool to move."""
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")

    def prepare(pg, connect=None):
        _, sm, sid, _, _ = _prepare(pg, connect, tmp_path, monkeypatch, spoolman_url)
        return pg, sm, sid, eo.Outbox().path, connect    # the unit's own default outbox is the one the checks read
    return prepare


@pytest.fixture
def kit(request, prepared):
    assert request.param is False and dm.read_mode().mode == dm.HOME
    return prepared(False)


def _until(check, what, limit=30):
    deadline = time.monotonic() + limit
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


@contextmanager
def _web_unit(sm, url, token_file):
    """The unit started as its factory and lifespan do it: nothing installs the sink or the sender here."""
    cfg = {"web": {"public_url": ORIGIN + "/filament", "lan": ["192.168.1.0/24"]}, "web_instructions": "Test service"}
    app = web_app.build_app(cfg, sm=sm, kit_api=slots.KitApi(url, token_file=token_file))
    assert not isinstance(event_sink.sink(), eo.OutboxSink)
    with TestClient(app, base_url=ORIGIN, client=("192.168.1.20", 50000)) as client:
        assert isinstance(event_sink.sink(), eo.OutboxSink)
        assert [t.is_alive() for t in threading.enumerate() if t.name == "event-outbox"] == [True]
        yield client
    assert not isinstance(event_sink.sink(), eo.OutboxSink)
    assert not [t for t in threading.enumerate() if t.name == "event-outbox"]


def _move(client, sid):
    reply = client.post(f"/intake/api/spools/{sid}", json={"location": TARGET, "dry_run": False},
                        headers={"Origin": ORIGIN})
    assert reply.status_code == 200, reply.text


def _check_move(sm, sid, event):
    assert sm.get(f"spool/{sid}")["location"] == TARGET
    assert event["kind"] == MOVE and event["subject"]["id"] == str(sid) and event["actor"] == eo.ACTOR_PHONE
    data = event["data"]
    assert data["batch"] and data["spool"] == str(sid)
    assert (data["before_location"], data["after_location"]) == ("Rack 1", TARGET)


def _paired_unit(tmp_path):
    token_file = tmp_path / "web" / "kit_token"
    slots.pair_token(token_file, pairing.WEB_ROLE)
    return token_file


def _web_start_delivers_one_move(kit, tmp_path):
    pg, sm, sid, path, connect = kit
    token_file = _paired_unit(tmp_path)
    sock = serving.bind()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    with _listen(api.create_app(sm=sm), sock):
        with _web_unit(sm, url, token_file) as unit:
            assert _read(pg) == []
            _move(unit, sid)
            _until(lambda: len(_read(pg)) == 1 and not eo.Outbox(path).pending(), "the move did not arrive")
    event, = _read(pg)
    _check_move(sm, sid, event)
    _writer(connect, [event])
    assert not eo.Outbox(path).pending()


def _hub_away_then_web_restart_delivers_once(kit, tmp_path, caplog):
    pg, sm, sid, path, connect = kit
    token_file = _paired_unit(tmp_path)
    sock = serving.bind()    # bound, not listening: connections are refused until the Hub starts
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    with caplog.at_level(logging.WARNING, logger=eo.log.name):
        with _web_unit(sm, url, token_file) as unit:
            _move(unit, sid)
            _until(lambda: "did not take 1 events" in caplog.text, "the sender never tried the absent Hub")
    waiting, = eo.Outbox(path).pending()
    assert _read(pg) == [] and sm.get(f"spool/{sid}")["location"] == TARGET
    with _listen(api.create_app(sm=sm), sock):
        with _web_unit(sm, url, token_file):
            _until(lambda: len(_read(pg)) == 1 and not eo.Outbox(path).pending(), "the waiting move did not arrive")
    event, = _read(pg)
    _check_move(sm, sid, event)
    assert event["at"] == waiting["at"] and event["data"] == waiting["data"]
    _writer(connect, [event])
    assert len(_read(pg)) == 1 and not eo.Outbox(path).pending()


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_web_start_delivers_one_move(kit, tmp_path):
    _web_start_delivers_one_move(kit, tmp_path)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_hub_away_then_web_restart_delivers_once(kit, tmp_path, caplog):
    _hub_away_then_web_restart_delivers_once(kit, tmp_path, caplog)
