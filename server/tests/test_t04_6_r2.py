"""T04-6 review points: a process without a write role (the web unit) gets an OSError kind and never "no pin"; a line
that cannot be saved puts the inventory's labels back; a code already stored as a digest needs no master key."""
from __future__ import annotations

import json

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from test_web_tools import _ensure_saved, _lib, add, env, item, readers, sm, store, tools  # noqa: F401
from spoolwarden import moved_store, pairing, station_client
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


def test_a_line_that_cannot_be_saved_puts_the_labels_back(tools, sm, spoolman_fake_store, monkeypatch):
    (spool,) = add(sm, item())
    fid = sm.get(f"spool/{spool}")["filament"]["id"]
    _ensure_saved("SUNLU", "PLA+", "PLA", bambu_parent=None, library=_lib(), store=None)

    def fail(*_args, **_kwargs):
        raise OSError("the save failed")

    monkeypatch.setattr(lines_mod, "save", fail)
    with pytest.raises(Exception):
        tools.add_filaments_to_line("SUNLU PLA+", [fid])
    extra = spoolman_fake_store["filaments"][fid].get("extra") or {}
    assert extra.get("line") in (None, json.dumps(""))


def test_a_stored_digest_needs_no_master_key(monkeypatch):
    def no_key():
        raise AssertionError("the master key was loaded")

    monkeypatch.setattr(pairing, "_digester", no_key)
    assert pairing._stored_digest({"digest": "abc"}) == "abc"
