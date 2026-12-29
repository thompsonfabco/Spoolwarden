"""A path that holds a control character reaches no route and no access check, on every Starlette version the Hub
allows: it is answered as an unknown path. The log line holds no text of the request, and a flood writes one line a minute."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from test_alerts_api import env, hub, phone, sm, store, web  # noqa: F401  (env, hub, sm, store are fixtures)

# Paths with a control character, as sent: a route plus a line feed (web-unit-only, public and setup page), other control
# characters, and one inside a path parameter
PATHS = [
    "/api/events/web%0A", "/api/auth/approver%0A", "/api/info%0A", "/api/hub%0A", "/setup%0A", "/setup/api/state%0A",
    "/api/events/web%0D", "/api/events/web%00", "/api/events/web%7F", "/api/events/web%C2%85", "/api/spools/1%0A",
    "/api/%09info",
]  # the refused paths
LINE = "refused a path with a control character: status=404"    # the whole log line: fixed words only


def _path_lines(caplog):
    return [record.getMessage() for record in caplog.records if "control character" in record.getMessage()]


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", PATHS)
def test_a_path_with_a_control_character_is_an_unknown_path(hub, caplog, method, path):  # noqa: F811
    unknown = hub.get("/api/no-such-route")    # the answer every unknown path gets
    with caplog.at_level(logging.WARNING):
        for headers in ({}, phone(), web()):
            r = hub.request(method, path, headers=headers, json={"events": []} if method == "POST" else None)
            assert (r.status_code, r.json()) == (404, unknown.json())
    assert _path_lines(caplog) == [LINE]


def test_a_flood_of_refused_paths_writes_one_line_and_the_next_one_counts_the_rest(hub, monkeypatch, caplog):  # noqa: F811
    from spoolwarden.setup_page import refusal_log
    now = SimpleNamespace(value=1000.0)    # the limiter's clock, in seconds
    monkeypatch.setattr(refusal_log, "time", SimpleNamespace(monotonic=lambda: now.value))
    with caplog.at_level(logging.WARNING):
        for n in range(50):    # other paths and methods of the caller share the line
            assert hub.request("GET" if n % 2 else "POST", f"/api/caller-text-{n}%0A").status_code == 404
        now.value += 59.9
        hub.get("/api/info%0A")
        assert _path_lines(caplog) == [LINE]
        now.value += 0.1
        hub.get("/api/info%0A")
    assert _path_lines(caplog) == [LINE, LINE + " (50 more left out since the last line)"]


def test_the_path_without_the_control_character_answers_as_before(hub):  # noqa: F811
    assert hub.get("/api/info").status_code == 200
    assert hub.post("/api/events/web", json={"events": []}, headers=phone()).status_code == 403


# The routes a line feed was proven or suspected to get past a check: web-unit-only, PC Sync, and setup page writes
GUARDED = [
    ("POST", "/api/events/web"), ("POST", "/api/auth/approver"), ("GET", "/api/sync/state"), ("PUT", "/api/sync/live"),
    ("PUT", "/api/sync/system"), ("POST", "/api/sync/rebuild"), ("GET", "/api/sync/build"), ("POST", "/api/sync/installed"),
    ("POST", "/api/sync/heartbeat"), ("POST", "/setup/api/modules"), ("POST", "/setup/api/printers"),
    ("POST", "/setup/api/readers"),
]  # (method, path) of each


def _record(app, reached):
    """Note in `reached` each request that a route of `app` takes: its real handler still answers."""
    for route in app.routes:
        def spy(scope, receive, send, inner=route.app, path=route.path):
            reached.append(path)
            return inner(scope, receive, send)
        route.app = spy


@pytest.mark.parametrize("method,path", GUARDED)
def test_no_guarded_route_is_reached_with_a_line_feed(hub, method, path):  # noqa: F811
    reached = []    # route patterns that took a request
    _record(hub.app, reached)
    body = None if method == "GET" else {}    # what the request carries
    hub.request(method, path, json=body)
    assert reached == [path]    # the route is real: without the line feed its handler takes the request
    unknown = hub.get("/api/no-such-route")    # the answer every unknown path gets
    for headers in ({}, phone(), web()):
        reached.clear()
        r = hub.request(method, path + "%0A", headers=headers, json=body)
        assert (r.status_code, r.json(), reached) == (404, unknown.json(), [])
