"""Finding F1 (owner report, Hub 0.8.1): the Slicer Presets page answered "Request too large." when asked to accept 1112
updates. The setup route read the accept body under the page's 16 KiB default; it now has a cap that fits the largest list
the API allows, and the same count limit as the API. The real route, the real body reader; only the build is replaced."""
from __future__ import annotations

import json

import pytest
from test_console_presets import app  # noqa: F401  (fixture)
from test_setup_page import H, client, env, post  # noqa: F401  (env is a fixture)

from spoolwarden.profiles import builds

MAX_COUNT = 2000       # names in one accept, as the API's own text says
MAX_NAME = 400         # characters in one name
OVER_CAP = 1 << 20     # a padding that puts the body over any cap the accept may have (about 1 MiB)


def _names(count: int, size: int) -> list[str]:
    """`count` distinct preset names, each exactly `size` characters."""
    return [f"{i:05d} ".ljust(size, "x") for i in range(count)]


def _accept(monkeypatch, count: int, size: int):
    calls = []
    monkeypatch.setattr(builds, "apply_updates", lambda **k: calls.append(k) or {"stamp": "s", "chosen": []})
    names = _names(count, size)
    return names, calls


def test_1112_updates_with_long_names_are_accepted(app, monkeypatch):  # noqa: F811
    names, calls = _accept(monkeypatch, 1112, 48)            # a Bambu-format name is about 46 characters: a body of about 60 KB
    body = {"all": True, "dry_run": False, "stamp": "s", "names": names}
    assert len(json.dumps(body)) > 48 * 1024
    r = post(client(app), "presets/updates", body)
    assert r.status_code == 200 and r.json()["dry_run"] is False
    assert calls[0]["only"] == set(names) and calls[0]["expect_stamp"] == "s"


def test_the_largest_list_the_api_allows_is_accepted(app, monkeypatch):  # noqa: F811
    names, calls = _accept(monkeypatch, MAX_COUNT, MAX_NAME)
    r = post(client(app), "presets/updates", {"all": True, "dry_run": False, "stamp": "s", "names": names})
    assert r.status_code == 200 and len(calls[0]["only"]) == MAX_COUNT


def test_one_name_more_than_the_api_allows_is_refused(app, monkeypatch):  # noqa: F811
    names, calls = _accept(monkeypatch, MAX_COUNT + 1, 20)
    r = post(client(app), "presets/updates", {"all": True, "dry_run": False, "stamp": "s", "names": names})
    assert r.status_code == 400 and calls == []


def test_a_name_longer_than_the_api_allows_is_refused(app, monkeypatch):  # noqa: F811
    names, calls = _accept(monkeypatch, 3, MAX_NAME + 1)
    r = post(client(app), "presets/updates", {"all": True, "dry_run": False, "stamp": "s", "names": names})
    assert r.status_code == 400 and calls == []


def test_a_body_over_the_accept_cap_is_still_too_large(app, monkeypatch):  # noqa: F811
    _, calls = _accept(monkeypatch, 1, 10)
    r = post(client(app), "presets/updates", {"all": True, "dry_run": False, "stamp": "s", "names": ["a"], "pad": "x" * OVER_CAP})
    assert r.status_code == 413 and calls == []


def test_the_other_writes_keep_the_small_default_cap(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(builds, "request_rebuild", lambda reason: pytest.fail("must not run"))
    r = post(client(app), "presets/build", {"pad": "x" * (20 * 1024)})
    assert r.status_code == 413
