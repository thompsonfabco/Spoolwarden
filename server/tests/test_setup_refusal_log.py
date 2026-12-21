"""A refused (403) or unavailable (503) Setup request leaves one Hub log line with the method and route as declared, the
status and a reason from a fixed list. Nothing the caller sent is in it, and a flood of requests writes one line a minute."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from test_setup_page import BASE, CODE, HOME, app, client, env, helper, manager, post  # noqa: F401
from spoolwarden.enterprise.store.errors import PermissionDenied, StoreUnavailable
from spoolwarden.helper import server
from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
from spoolwarden.setup_page import Refused, SetupPage, proxy


def _hub_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name.startswith("spoolwarden.setup_page") and "setup: refused" in r.getMessage()]


@pytest.mark.parametrize("status,error,code", [(403, PermissionDenied, "forbidden"),
                                               (503, StoreUnavailable, "ent_db_unavailable")])
def test_a_refusal_of_the_helper_is_logged_by_the_hub(app, helper, env, monkeypatch, caplog, status, error, code):  # noqa: F811
    def refuse(req, *args, **kw):
        raise error()

    monkeypatch.setattr(server, "_enterprise_enabled", lambda: True)
    monkeypatch.setattr(server, "_access", refuse)
    monkeypatch.setattr(server, "_helper_event", lambda *args, **kw: None)
    with caplog.at_level(logging.INFO):
        reply = post(client(app), "backups/list")
    assert reply.status_code == status and reply.json()["code"] == code
    assert _hub_lines(caplog) == [f"setup: refused POST /setup/api/backups/list: status={status} reason={code}"]
    assert CODE not in caplog.text


@pytest.mark.parametrize("enterprise_route", [False, True])
def test_the_line_holds_no_name_body_or_sentence(env, monkeypatch, caplog, enterprise_route):  # noqa: F811
    page = SetupPage(hosts=lambda: {"kit.local"})

    async def refuse(request, *body):
        raise Refused(403, "Bench phone may not do this", name="Bench phone", code="bench_phone")

    async def authorized(*args, **kwargs):
        return {}, None, None

    monkeypatch.setattr(SetupPage, "_lan", lambda *args: True)
    monkeypatch.setattr(SetupPage, "_host_ok", lambda *args: True)
    monkeypatch.setattr(SetupPage, "_authorize_request", authorized)
    monkeypatch.setattr(proxy, "sign_in_gate", lambda: (True, None))
    monkeypatch.setattr(proxy, "_read_network_state", lambda: ((), (None, False)))
    route = EnterpriseRouteCtx(page).guard_auth(refuse) if enterprise_route else page.guard(refuse)
    hub = TestClient(Starlette(routes=[Route("/setup/api/things/{name}/{part:path}", route, methods=["POST"])]),
                     base_url=BASE, client=HOME)
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        reply = hub.post("/setup/api/things/Bench phone/a/b?key=query-secret", json={"code": CODE})
    assert reply.status_code == 403
    assert _hub_lines(caplog) == ["setup: refused POST /setup/api/things/{name}/{part:path}: status=403 reason=refused"]
    kit = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("spoolwarden"))
    assert not any(word in kit for word in ("Bench", "bench", "query-secret", CODE))


@pytest.mark.parametrize("status", [200, 400, 401, 409])
def test_other_answers_leave_no_refusal_line(env, monkeypatch, caplog, status):  # noqa: F811
    async def answer(request, body):
        return JSONResponse(json.loads('{"code": "some_code"}'), status)

    page = SetupPage(hosts=lambda: {"kit.local"})
    hub = TestClient(Starlette(routes=[Route("/setup/api/state", page.guard(answer))]), base_url=BASE, client=HOME)
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        assert hub.get("/setup/api/state").status_code == status
    assert not _hub_lines(caplog)


WRONG_HOST = {"Host": "attacker.example.net"}  # refused before any sign-in


@pytest.mark.parametrize("path,route", [
    ("/setup/api/printers/A/camera/%0DERROR%20spoolwarden:%20administrator%20signed%20in%1B%5B2J/A",
     "/setup/api/printers/{serial}/camera/{name:path}"),
    ("/setup/api/printers/A/camera/" + "x" * 20_000 + "/A", "/setup/api/printers/{serial}/camera/{name:path}"),
], ids=["control_codes", "long"])
def test_a_caller_without_sign_in_puts_no_text_in_the_line(app, env, caplog, path, route):  # noqa: F811
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        assert client(app).get(path, headers=WRONG_HOST).status_code == 403
    line, = _hub_lines(caplog)
    assert line.isprintable() and len(line) < 200 and "administrator" not in line and "query-secret" not in line
    assert _hub_lines(caplog) == [f"setup: refused GET {route}: status=403 reason=wrong_host"]


@pytest.mark.parametrize("path", ["/setup/api/state%0A", "/setup/api/state%0A?code=query-secret"],
                         ids=["line_feed", "query"])
def test_a_path_with_a_trailing_line_feed_reaches_no_route(app, env, caplog, path):  # noqa: F811
    """The path check answers it as a path the Hub does not have, before the page's Host check, with one clean line."""
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        answer = client(app).get(path, headers=WRONG_HOST)
        lines = [r.getMessage() for r in caplog.records if r.name.startswith("spoolwarden")]
        unknown = client(app).get("/setup/api/no-such-path", headers=WRONG_HOST)
    assert (answer.status_code, answer.text) == (404, unknown.text) and unknown.status_code == 404
    assert _hub_lines(caplog) == []
    line, = [text for text in lines if "control character" in text]
    assert line.isprintable() and len(line) < 200 and "query-secret" not in line


def test_a_flood_writes_one_line_and_the_next_one_counts_the_rest(app, env, monkeypatch, caplog):  # noqa: F811
    hub = client(app)
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        for n in range(200):                # other values of the caller are the same route
            assert hub.get(f"/setup/api/printers/name-{n}/camera/{n}?n={n}", headers=WRONG_HOST).status_code == 403
        assert len(_hub_lines(caplog)) == 1
        from spoolwarden.setup_page import refusal_log
        assert len(refusal_log._LINES._kept) == 1
        first = refusal_log._LINES._kept[("/setup/api/printers/{serial}/camera/{name:path}", "wrong_host")][0]
        now = SimpleNamespace(value=first + 59.9)
        monkeypatch.setattr(refusal_log, "time", SimpleNamespace(monotonic=lambda: now.value))
        hub.get("/setup/api/printers/A/camera/B", headers=WRONG_HOST)
        assert len(_hub_lines(caplog)) == 1
        hub.get("/setup/api/state", headers=WRONG_HOST)       # another route has its own line
        now.value = first + 60.0
        hub.get("/setup/api/printers/A/camera/B", headers=WRONG_HOST)
    assert _hub_lines(caplog)[1:] == [
        "setup: refused GET /setup/api/state: status=403 reason=wrong_host",
        "setup: refused GET /setup/api/printers/{serial}/camera/{name:path}: status=403 reason=wrong_host "
        "(200 more left out since the last line)"]


def test_the_count_store_has_a_fixed_size(monkeypatch):
    from spoolwarden.setup_page import refusal_log
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(refusal_log, "time", SimpleNamespace(monotonic=lambda: now.value))
    monkeypatch.setattr(refusal_log, "MAX_KEPT", 3)
    lines = refusal_log.RefusalLines()
    assert [lines.take((f"/{n}", "refused")) for n in range(3)] == [((f"/{n}", "refused"), 0) for n in range(3)]
    assert lines.take(("/0", "refused")) is None
    assert lines.take(("/3", "refused")) == (("other routes", "refused"), 0)
    assert all(lines.take((f"/{n}", "refused")) is None for n in range(4, 50)) and len(lines._kept) == 4
    now.value += refusal_log.WINDOW_S           # old entries make room; none of their counts is lost
    assert lines.take(("/60", "refused")) == (("/60", "refused"), 0)
    assert [lines.take((f"/{n}", "refused")) for n in (61, 62)] == [(("/61", "refused"), 0), (("other routes", "refused"), 47)]
    assert len(lines._kept) == 3


def test_pages_log_like_the_api_and_static_files_stay_silent(app, env, monkeypatch, caplog):  # noqa: F811
    hub = client(app)
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        for path in ("/", "/setup", "/setup/display"):
            assert hub.get(path, headers=WRONG_HOST).status_code == 403
        assert _hub_lines(caplog) == ["setup: refused GET /: status=403 reason=wrong_host",
                                      "setup: refused GET /setup: status=403 reason=wrong_host",
                                      "setup: refused GET /setup/display: status=403 reason=refused"]
        caplog.clear()

        def offline(*args):
            raise StoreUnavailable("offline")

        monkeypatch.setattr(SetupPage, "_lan", offline)
        for path in ("/setup", "/setup/display", "/setup/api/display/status", "/setup/setup_core.js"):
            assert hub.get(path).status_code == 503
    assert _hub_lines(caplog) == [f"setup: refused GET {path}: status=503 reason=ent_db_unavailable"
                                  for path in ("/setup", "/setup/display", "/setup/api/display/status")]


def test_a_request_without_a_declared_route_is_an_unknown_route(env, caplog):  # noqa: F811
    import asyncio

    async def unused(request, body):
        pytest.fail("a refused request reached the handler")

    scope = {"type": "http", "method": "INVENTED", "path": "/caller text", "raw_path": b"/caller%20text", "root_path": "",
             "scheme": "https", "query_string": b"", "headers": [(b"host", b"attacker.example.net")], "client": HOME,
             "server": ("kit.local", 8710)}
    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        reply = asyncio.run(SetupPage(hosts=lambda: {"kit.local"}).guard(unused)(Request(scope)))
    assert reply.status_code == 403
    assert _hub_lines(caplog) == ["setup: refused - unknown route: status=403 reason=wrong_host"]


@pytest.mark.parametrize("where", ["setup page: ", "", "intake: "], ids=["setup", "api", "intake"])
def test_a_flood_of_database_mode_refusals_writes_one_line_a_minute(env, monkeypatch, caplog, where):  # noqa: F811
    from spoolwarden import datastore_mode
    from spoolwarden.api import middleware
    from spoolwarden.setup_page import auth_gate, refusal_log
    from spoolwarden.web.intake.app import IntakeApp
    asked = SimpleNamespace(url=SimpleNamespace(path="/text-of-the-caller"))
    answer = {"setup page: ": auth_gate._store_error_json, "": middleware._datastore_refusal_response,
              "intake: ": lambda exc: IntakeApp._handle_api_exception(IntakeApp.__new__(IntakeApp), asked, exc)}[where]
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(refusal_log, "time", SimpleNamespace(monotonic=lambda: now.value))

    def ask(reason, times):
        for n in range(times):      # the detail may differ for each request
            assert answer(datastore_mode.DatastoreRefused(reason, f"detail {n}")).status_code == 503
        return [r.getMessage() for r in caplog.records if "datastore refusal" in r.getMessage()]

    with caplog.at_level(logging.INFO, logger="spoolwarden"):
        assert ask("migrating", 200) == [f"{where}datastore refusal: migrating (detail 0)"]
        assert ask("sealed_source", 1)[1:] == [f"{where}datastore refusal: sealed_source (detail 0)"]
        now.value += refusal_log.WINDOW_S
        assert ask("migrating", 5)[2:] == [
            f"{where}datastore refusal: migrating (detail 0) (199 more left out since the last line)"]
