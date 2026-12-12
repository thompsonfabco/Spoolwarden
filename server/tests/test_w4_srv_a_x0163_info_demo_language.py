"""RTA-X0163: `GET /api/info` and `GET /api/hub` carry `demo` (bool) and `language` (the Hub's language code), the two
keys the Android app reads to show the demo notice and the Hub's language."""
from __future__ import annotations

from types import SimpleNamespace

from spoolwarden import config, demo, hub_view, languages
from spoolwarden.api import routes_core


def _info(monkeypatch):
    monkeypatch.setattr(config, "load", lambda *a, **k: {"server_name": "Hub"})
    monkeypatch.setattr(routes_core, "_apk_version", lambda: None)
    monkeypatch.setattr(routes_core.pairing, "hub_id", lambda: "0" * 32)
    monkeypatch.setattr(routes_core.config, "look", lambda c: "console")
    return routes_core.info_body(SimpleNamespace(on=frozenset({"server"})))


def test_x0163_info_says_demo_and_language(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(languages, "status", lambda: {"hub": "de", "languages": [], "available": []})
    body = _info(monkeypatch)
    assert body["demo"] is False and body["language"] == "de"


def test_x0163_info_says_when_the_demo_is_on(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: True)
    monkeypatch.setattr(languages, "status", lambda: {"hub": "en", "languages": [], "available": []})
    body = _info(monkeypatch)
    assert body["demo"] is True and body["language"] == "en"


def test_x0163_an_unreadable_language_state_leaves_the_key_out_of_doubt(monkeypatch):
    def broken():
        raise OSError("unreadable")
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(languages, "status", broken)
    body = _info(monkeypatch)
    assert body["language"] is None        # the app's "older Hub" value: it keeps its own choice


def test_x0163_hub_says_demo_and_language(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(languages, "status", lambda: {"hub": "ru", "languages": [], "available": []})
    out = hub_view.build({"server_name": "Hub", "modules": {}}, getting_started={}, paired=[], readers=[])
    assert out["demo"] is False and out["language"] == "ru"
