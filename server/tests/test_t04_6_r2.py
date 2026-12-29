"""T04-6 review points: a process without a write role (the web unit) gets an OSError kind and never "no pin"; a line
that cannot be saved puts the inventory's labels back; a code already stored as a digest needs no master key."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from test_web_tools import Problem, _ensure_saved, _lib, add, env, item, readers, sm, store, tools  # noqa: F401
from spoolwarden import datastore_mode, moved_store, pairing, station_client
from spoolwarden.api import routes_web_station
from spoolwarden.profiles import lines as lines_mod


def test_a_process_without_a_write_role_gets_an_oserror(moved_pg):
    with pytest.raises(OSError):
        with moved_store.write("web"):
            pass


def test_the_web_unit_never_reads_a_station_or_a_pin_as_absent(moved_pg, monkeypatch):
    monkeypatch.setattr(moved_store, "_process", lambda process: "web")
    with pytest.raises(moved_store.Unreachable):
        station_client._station_info()
    with pytest.raises(moved_store.Unreachable):
        station_client.pin_get("tag", "https://reader.test")


def test_a_line_that_cannot_be_saved_says_what_changed_and_a_repeat_changes_nothing_twice(
        tools, sm, monkeypatch):
    (spool,) = add(sm, item())
    fid = sm.get(f"spool/{spool}")["filament"]["id"]
    _ensure_saved("SUNLU", "PLA+", "PLA", bambu_parent=None, library=_lib(), store=None)
    save = lines_mod.save

    def fail(*_args, **_kwargs):
        raise OSError("the disk is full")

    monkeypatch.setattr(lines_mod, "save", fail)
    with pytest.raises(Problem, match=f"not saved.*filament {fid} now has extra.line"):
        tools.add_filaments_to_line("SUNLU PLA+", [fid])
    assert sm.get(f"filament/{fid}")["extra"]["line"] == json.dumps("PLA+")
    monkeypatch.setattr(lines_mod, "save", save)
    patches = []  # the inventory changes of the repeat
    real = sm.patch
    monkeypatch.setattr(sm, "patch", lambda *args: (patches.append(args), real(*args))[1])
    tools.add_filaments_to_line("SUNLU PLA+", [fid])
    assert patches == []


@pytest.mark.parametrize("answer", [OSError("away"), "not a dict"])
def test_the_web_unit_never_reads_a_silent_hub_as_no_pairing(monkeypatch, answer):
    class Kit:
        def post(self, path, body):
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(moved_store, "in_database", lambda code: True)
    monkeypatch.setattr(station_client, "_hub_channel", Kit())
    monkeypatch.setattr(moved_store, "_process", lambda process: "web")
    for ask in (station_client._station_info, lambda: station_client.pin_get("tag", "https://reader.test")):
        with pytest.raises(moved_store.Unreachable):
            ask()


def test_the_web_unit_takes_the_station_and_the_pins_from_the_hub(monkeypatch):
    asked = []  # the paths asked

    class Kit:
        def post(self, path, body):
            asked.append(path)
            return {"station": {"fp": "ab", "port": 443}, "fingerprint": "cd"}

    monkeypatch.setattr(moved_store, "in_database", lambda code: True)
    monkeypatch.setattr(station_client, "_hub_channel", Kit())
    monkeypatch.setattr(moved_store, "_process", lambda process: "web")
    assert station_client._station_info() == {"fp": "ab", "port": 443}
    assert station_client.pin_get("tag", "https://reader.test") == "cd"
    assert asked == ["/api/web/station/info", "/api/web/station/pin"]


def test_a_stored_digest_needs_no_master_key(monkeypatch):
    def no_key():
        raise AssertionError("the master key was loaded")

    monkeypatch.setattr(pairing, "_digester", no_key)
    assert pairing._stored_digest({"digest": "abc"}) == "abc"


def test_the_first_pin_stays_when_another_is_sent(moved_pg):
    assert station_client.pin_keep("reader", "https://reader.test:443", "AA" * 32) == "aa" * 32
    assert station_client.pin_keep("reader", "https://reader.test:443", "bb" * 32) == "aa" * 32


def test_the_hub_route_takes_both_kinds_of_pin():
    for kind in ("tag", "reader"):
        assert routes_web_station._key({"kind": kind, "key": "https://reader.test"}) == (kind, "https://reader.test")
    with pytest.raises(ValueError):
        routes_web_station._key({"kind": "other", "key": "https://reader.test"})


@pytest.mark.parametrize("device", [None, "a-phone"])
def test_only_the_web_unit_may_ask_for_the_station(monkeypatch, device):
    monkeypatch.setattr(routes_web_station, "_device_kind", lambda *_args: "phone")
    request = SimpleNamespace(state=SimpleNamespace(device=device))
    for route in routes_web_station.ROUTES:
        assert asyncio.run(route.handler(request)).status_code == 403


@pytest.mark.parametrize("refusal", [datastore_mode.DatastoreRefused, moved_store.Unreachable])
def test_a_database_refusal_after_the_labels_keeps_its_type(tools, sm, monkeypatch, refusal):
    (spool,) = add(sm, item())
    fid = sm.get(f"spool/{spool}")["filament"]["id"]
    _ensure_saved("SUNLU", "PLA+", "PLA", bambu_parent=None, library=_lib(), store=None)
    error = (refusal("unreadable") if refusal is datastore_mode.DatastoreRefused
             else refusal("the database is away", reason="test"))

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(lines_mod, "save", fail)
    with pytest.raises(refusal):
        tools.add_filaments_to_line("SUNLU PLA+", [fid])
