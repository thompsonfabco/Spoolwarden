"""Overview device names require authority on this request, even with a warm status cache."""

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import helper, setup_code, setup_page, status
from spoolwarden.enterprise import policy, rbac, sessions, users
from spoolwarden.setup_console import device_tab
from test_enterprise_users_sessions import enterprise_env  # noqa: F401

BASE = "https://workshop-hub:8710"
PATH = "/setup/api/overview"
CODE = "24681357"
COUNT = "2 devices are out of date."
NAMED = "2 devices are out of date: Orchard phone, Desk reader."


def _policy(*, login, fallback):
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=login, setup_code_fallback=fallback, local_accounts=True,
                           rbac=True, mfa_require_admins=False)
    policy.save_policy(rule)


@pytest.fixture
def overview(enterprise_env, monkeypatch):
    monkeypatch.setenv("FK_SETUP_RUN", str(enterprise_env / "run"))
    setup_code.write(CODE)
    _policy(login=False, fallback=False)
    monkeypatch.setattr(device_tab, "rows", lambda: [
        {"kind": "phone", "name": "Orchard\nphone", "out_of_date": True},
        {"kind": "reader", "name": "Desk\nreader", "out_of_date": True},
    ])
    # Skip unrelated service probes while retaining the real warning builder and cache.
    monkeypatch.setattr(status, "collect", lambda *args: [status.device_warning()])
    page = setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 5000)) as hub:
        hub.headers.update({"Origin": BASE})
        yield hub, page


def _private(text):
    assert "Orchard" not in text and "Desk" not in text
    assert CODE not in text and "grant_ref" not in text


def _warning(response, expected):
    assert response.status_code == 200, response.text
    assert CODE not in response.text and "grant_ref" not in response.text
    if expected == COUNT:
        _private(response.text)
    row, = response.json()["rows"]
    assert row["key"] == "devices.out-of-date"
    assert row["text"] == expected
    assert row["device_count"] == 2
    if expected == COUNT:
        assert "device_names" not in row
    else:
        assert row["device_names"] == ["Orchard phone", "Desk reader"]
    return row


def test_valid_code_names_both_devices(overview):
    hub, page = overview
    locked = _warning(hub.get(PATH), COUNT)
    assert not hub.cookies
    _warning(hub.post(PATH, json={"code": CODE}), NAMED)
    # Pairing state changes the cache stamp. Inspect the POST entry before GET can replace it.
    _private(str(page.overview_cache.value))
    assert page.overview_cache.value[0]["text"] == COUNT
    assert _warning(hub.get(PATH), COUNT) == locked


@pytest.mark.parametrize("case", ["lower", "missing-level", "missing-reference", "wrong-client", "unavailable"])
def test_grant_must_be_explicit_and_valid_for_this_client(overview, case, caplog):
    hub, page = overview
    calls = []
    references = []

    def transport(req):
        calls.append(req["op"])
        if req["op"] != "check":
            return helper.handle(req)
        if case == "wrong-client":
            req = {**req, "client": "192.0.2.87"}
        reply = helper.handle(req)
        references.append(reply["grant_ref"])
        if case == "lower":
            reply["admin_level"] = False
        elif case == "missing-level":
            del reply["admin_level"]
        elif case == "missing-reference":
            del reply["grant_ref"]
        elif case == "unavailable":
            return {"ok": True, "db_unavailable": True}
        return reply

    page.helper = transport
    response = hub.post(PATH, json={"code": CODE})
    assert calls == ["station_pairing", "check"]
    if case == "wrong-client":
        assert response.status_code == 401
    elif case == "unavailable":
        assert response.status_code == 503
        assert response.json()["code"] == "ent_db_unavailable"
    else:
        _warning(response, COUNT)
    locked = hub.get(PATH)
    _warning(locked, COUNT)
    observed = response.text + locked.text + str(page.overview_cache.value) + caplog.text
    _private(observed)
    assert references[0] not in observed


def test_wrong_code_stops_at_station_pairing(overview):
    hub, page = overview
    calls = []

    def transport(req):
        calls.append(req["op"])
        return helper.handle(req)

    page.helper = transport
    response = hub.post(PATH, json={"code": "00000000"})
    assert response.status_code == 403
    assert calls == ["station_pairing"]
    _private(response.text)


def test_pre_admin_fallback_respects_policy(overview):
    hub, _ = overview
    _policy(login=True, fallback=True)
    _warning(hub.post(PATH, json={"code": CODE}), NAMED)
    _policy(login=True, fallback=False)
    denied = hub.post(PATH, json={"code": CODE})
    assert denied.status_code == 401
    assert denied.json()["login_required"] is True
    _private(denied.text)


def test_signed_in_station_operator_cannot_elevate_with_code(overview):
    hub, _ = overview
    _policy(login=True, fallback=False)
    rbac.create_role("station_operator", "Station operator", sections={"spools": rbac.RO},
                     functions={"devices.stations": rbac.RW})
    operator = users.create_user("station-operator", "station_operator", password="workshop-pass-12345")
    enterprise_seal.enrol_totp(operator["id"])
    token, _ = enterprise_seal.mint_test_session(operator, mfa_satisfied=True, seal=True)
    hub.cookies.set(sessions.SESSION_COOKIE, token)
    _warning(hub.post(PATH, json={"code": CODE}), COUNT)
