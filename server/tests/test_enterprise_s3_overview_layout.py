"""Server wave 3, auth group: a broken stored dashboard layout does not lock an account out of its own layout
(RTA-X0186)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from spoolwarden.setup_console import overview_layout

BROKEN_ROWS = ("{not json", json.dumps([{"id": "gone-widget", "visible": True}]), json.dumps({"id": "start"}),
               json.dumps([{"id": "start"}]))   # bad JSON, an unknown card, not a list, a row without its flag


def _request():
    principal = SimpleNamespace(type="user", id="usr_1", session_id="ses_1")
    return SimpleNamespace(state=SimpleNamespace(principal=principal, multiuser_login=True), cookies={},
                           url=SimpleNamespace(scheme="https"))


@pytest.fixture
def stored(tmp_path, monkeypatch):
    monkeypatch.setattr(overview_layout.config, "paths", lambda: SimpleNamespace(state=tmp_path, etc=tmp_path, web=tmp_path, backups=tmp_path))
    monkeypatch.setattr(overview_layout.demo, "is_on", lambda: False)
    profile = overview_layout._profile(_request())

    def put(raw):
        with closing(sqlite3.connect(tmp_path / "overview-layout.sqlite3")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS layouts (account TEXT PRIMARY KEY, widgets TEXT NOT NULL)")
            db.execute("INSERT OR REPLACE INTO layouts VALUES (?, ?)", (profile, raw))
    return put


@pytest.mark.parametrize("raw", BROKEN_ROWS)
def test_x0186_a_broken_stored_layout_reads_as_the_default(stored, raw):
    stored(raw)
    view = overview_layout._layout(_request())
    assert view["widgets"] == overview_layout.normalize([])


@pytest.mark.parametrize("raw", BROKEN_ROWS)
def test_x0186_a_reset_over_a_broken_stored_layout_saves(stored, raw):
    stored(raw)
    revision = overview_layout._layout(_request())["revision"]
    wanted = [{"id": w, "visible": w != "usage"} for w in overview_layout.WIDGETS]
    saved = overview_layout._layout(_request(), {"revision": revision, "widgets": wanted})
    assert saved["widgets"] == wanted
    assert overview_layout._layout(_request())["widgets"] == wanted
