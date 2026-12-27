"""Voice at the public address with Enterprise roles on: the web unit passes a signed-in person's change and test on
with that person's session, and the Hub judges them by the person's right. The web unit's role stays as it is."""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
from spoolwarden import config, station_client
from spoolwarden.enterprise import policy, rbac, sessions, users
from spoolwarden.web import mcp_tools, slots
from spoolwarden.web.intake import IntakeApp
from test_r88_voice_routes import StubStation
from test_w01_save_records_r2_pg import (PASSWORD, PUBLIC, _unit_api, client, connection, hub, pg,  # noqa: F401
                                         served, moved_pg)

WRITES = (("PATCH", "/intake/api/voice", {"volume": 75}), ("POST", "/intake/api/voice/test", {}))  # the page's two
OTHERS = (("GET", "/api/station"), ("GET", "/api/station/hello"), ("POST", "/api/station/telemetry"),
          ("GET", "/api/station/tag/04A1B2C3"), ("POST", "/api/station/recognize"), ("POST", "/api/station/save"),
          ("POST", "/api/station/return"))  # the Weigh Station's routes: closed to the web unit


@pytest.fixture
def voice(served, monkeypatch):  # noqa: F811
    """(page service, Hub address, stub station) with both public flags on."""
    stub = StubStation()
    monkeypatch.setattr(station_client, "call", stub)
    cfg = config.load()
    cfg["station"] = {**cfg.get("station", {}), "url": "http://127.0.0.1:5003"}
    cfg["web"] = {**cfg["web"], "printer_changes": True, "public_changes": True}
    config.save(cfg)
    page, url = served
    return page, url, stub


def _roles_on(**toggles) -> None:
    found = policy.load_policy()
    found["toggles"].update({"local_accounts": True, **toggles})
    policy.save_policy(found)


def _person(role: str) -> str:
    user = users.create_user(f"{role}-person", role, password=PASSWORD)
    return enterprise_seal.mint_test_session(user, kind="browser", auth_method="local")[0]


def _send(visitor, method, path, body):
    return visitor.request(method, path, json=body, headers={"Origin": PUBLIC})


def _writes(stub) -> int:
    return sum(1 for _url, method, _path, _body in stub.calls if method != "GET")


@pytest.mark.parametrize("toggles", [{"multiuser_login": True}, {"multiuser_login": True, "rbac": True}],
                         ids=["multiuser", "multiuser+rbac"])
@pytest.mark.parametrize("role,may", [("administrator", True), ("speaker", True), ("operator", False),
                                      ("viewer", False)])
def test_a_signed_in_person_is_judged_by_their_right(voice, toggles, role, may):
    page, _url, stub = voice
    rbac.create_role("speaker", "speaker", None, {"devices.stations": rbac.RW})
    _roles_on(**toggles)
    visitor = page.visitor(_person(role))
    shown = visitor.get("/intake/api/voice")
    assert shown.status_code == 200 and shown.json().get("may_change", True) is may, shown.text
    for method, path, body in WRITES:
        r = _send(visitor, method, path, body)
        assert r.status_code == (200 if may else 403), (path, r.text)
    assert (_writes(stub) > 0) is may


@pytest.mark.parametrize("cookie", [None, "fks_forged", "expired"], ids=["signed-out", "forged", "expired"])
def test_no_valid_session_changes_nothing(voice, connection, cookie):  # noqa: F811
    page, _url, stub = voice
    _roles_on(multiuser_login=True, rbac=True)
    if cookie == "expired":
        cookie = _person("administrator")
        assert connection.execute("DELETE FROM auth.session").rowcount
    visitor = page.visitor(cookie)
    for method, path, body in WRITES:
        assert _send(visitor, method, path, body).status_code == 401, path
    assert _writes(stub) == 0


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_at_home_too_the_group_is_not_shown_without_the_right(voice, hub, role):  # noqa: F811
    page, _url, _stub = voice
    _roles_on(multiuser_login=True, rbac=True)
    tools = mcp_tools.Tools(hub, kit_api=page.kit, kit_writes=True, hub_saves=True)
    app = Starlette(routes=IntakeApp(tools, public_url=None, lan_cidrs=["127.0.0.0/8"], kit_api=page.kit,
                                      host_ok=lambda r: True).routes())  # the home page
    visitor = TestClient(app, base_url="https://fkhost", client=("127.0.0.1", 50000))
    visitor.cookies.set(sessions.SESSION_COOKIE, _person(role))
    shown = visitor.get("/intake/api/voice")
    assert shown.status_code == 200 and shown.json()["may_change"] is False, shown.text


def test_a_session_that_ends_after_the_pages_check_is_asked_to_sign_in(voice, connection, monkeypatch):  # noqa: F811
    page, _url, stub = voice
    _roles_on(multiuser_login=True, rbac=True)
    visitor = page.visitor(_person("administrator"))
    real = IntakeApp._person

    def ended(self, request):
        connection.execute("DELETE FROM auth.session")
        return real(self, request)

    monkeypatch.setattr(IntakeApp, "_person", ended)
    r = _send(visitor, *WRITES[0])
    assert r.status_code == 401 and r.json()["code"] == "session_expired", r.text
    assert _writes(stub) == 0


def test_roles_without_a_sign_in_are_refused_as_before(voice):
    page, _url, stub = voice
    _roles_on(rbac=True)
    visitor = page.visitor()
    assert visitor.get("/intake/api/voice").json()["may_change"] is False
    for method, path, body in WRITES:
        r = _send(visitor, method, path, body)
        assert r.status_code == 403 and "devices.stations" in r.text, r.text
    assert _writes(stub) == 0


@pytest.mark.parametrize("printer,public", [(False, False), (True, False), (False, True), (True, True)])
def test_the_flags_still_decide_first(voice, printer, public):
    page, _url, stub = voice
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "printer_changes": printer, "public_changes": public}
    config.save(cfg)
    _roles_on(multiuser_login=True, rbac=True)
    visitor = page.visitor(_person("administrator"))
    for method, path, body in WRITES:
        r = _send(visitor, method, path, body)
        assert r.status_code == (200 if printer and public else 403), (path, r.text)
    assert (_writes(stub) > 0) is (printer and public)


def test_the_web_units_own_token_reaches_no_station_route(voice):
    page, url, stub = voice
    _roles_on(multiuser_login=True, rbac=True)
    own = _unit_api(url, page.kit._token_file())
    vouched = {"X-Forwarded-For": "127.0.0.1", "X-Spoolwarden-Web-Unit": own._token()}
    for method, path in (("PATCH", "/api/voice"), ("POST", "/api/voice/test"), *OTHERS):
        for headers in (None, vouched):      # the header that vouches for an address gives no right
            with pytest.raises(slots.SlotError) as refused:
                own._call(method, path, None if method in ("GET", "DELETE") else {}, headers)
            assert refused.value.http == 403, (method, path)
    assert _writes(stub) == 0
