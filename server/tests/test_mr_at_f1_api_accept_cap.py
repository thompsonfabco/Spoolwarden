"""Finding F1: the accept routes of the API and the phone web app's second hop counted up to 2000 names but read the
body under 64 KiB, so a long-named list of 2000 never fit. Count limit and body cap now agree. Real routes and reader."""
from __future__ import annotations

import pytest

from spoolwarden import pairing, web_access
from spoolwarden.profiles import builds
from spoolwarden.web import slots

from test_presets_updates import env  # noqa: F401  (fixture)
from test_presets_updates_app import app  # noqa: F401  (fixture)

ROUTES = ["/api/profiles/updates/accept", "/api/profiles/web/updates_accept"]       # the two accept routes with a 64 KiB reader before the fix

MAX_COUNT = 2000       # names in one accept, as the API's own text says
MAX_NAME = 400         # characters in one name
OVER_CAP = 1 << 20     # a padding that puts the body over any cap the accept may have (about 1 MiB)


def _names(count: int, size: int) -> list[str]:
    """`count` distinct preset names, each exactly `size` characters."""
    return [f"{i:05d} ".ljust(size, "x") for i in range(count)]


def _headers(path: str, h: dict) -> dict:
    """The device token for the API route; the web unit's own token for the route only the web unit may call."""
    if "/web/" not in path:
        return h
    return {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue(slots.INTAKE_DEVICE, role=web_access.WEB_ROLE).code)}


@pytest.fixture
def seen(monkeypatch):
    calls = []
    monkeypatch.setattr(builds, "apply_updates", lambda **k: calls.append(k) or {"stamp": "s", "chosen": []})
    return calls


@pytest.mark.parametrize("path", ROUTES)
def test_the_largest_list_the_count_limit_allows_fits_the_body_cap(app, seen, path):  # noqa: F811
    c, h, sm = app
    names = _names(MAX_COUNT, MAX_NAME)
    r = c.post(path, headers=_headers(path, h), json={"stamp": "s", "names": names})
    assert r.status_code == 200 and len(seen[0]["only"]) == MAX_COUNT


@pytest.mark.parametrize("path", ROUTES)
def test_a_body_over_the_accept_cap_is_refused_as_too_large(app, seen, path):  # noqa: F811
    c, h, sm = app
    r = c.post(path, headers=_headers(path, h), json={"stamp": "s", "names": ["a"], "pad": "x" * OVER_CAP})
    assert r.status_code == 413 and r.json()["error"] == "too_large" and seen == []


def test_the_other_json_routes_keep_the_64_kib_cap(app, seen):  # noqa: F811
    c, h, sm = app
    r = c.post("/api/profiles/restore-deleted", headers=h, json={"pad": "x" * (64 * 1024 + 1)})
    assert r.status_code == 413
