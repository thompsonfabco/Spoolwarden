"""A path that holds a control character reaches no route and no access check, on every Starlette version the Hub
allows: it is answered as an unknown path, with one log line."""
from __future__ import annotations

import logging

import pytest

from test_alerts_api import env, hub, phone, sm, store, web  # noqa: F401  (env, hub, sm, store are fixtures)

# Paths with a control character, as sent: a route plus a line feed (web-unit-only, public and setup page), other control
# characters, and one inside a path parameter
PATHS = [
    "/api/events/web%0A", "/api/auth/approver%0A", "/api/info%0A", "/api/hub%0A", "/setup%0A", "/setup/api/state%0A",
    "/api/events/web%0D", "/api/events/web%00", "/api/events/web%7F", "/api/events/web%C2%85", "/api/spools/1%0A",
    "/api/%09info",
]  # the refused paths


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", PATHS)
def test_a_path_with_a_control_character_is_an_unknown_path(hub, caplog, method, path):  # noqa: F811
    unknown = hub.get("/api/no-such-route")    # the answer every unknown path gets
    for headers in ({}, phone(), web()):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            r = hub.request(method, path, headers=headers, json={"events": []} if method == "POST" else None)
        assert (r.status_code, r.json()) == (404, unknown.json())
        lines = [record.getMessage() for record in caplog.records if "control character" in record.getMessage()]
        assert len(lines) == 1, lines
        assert not any(c in lines[0] for c in "\r\n\0\x7f\x85\t"), ascii(lines[0])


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
