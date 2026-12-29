"""The admin address list with sign-in for several users off (runtime-2 finding 1): the phone page and an older pairing
on /api refuse a left-out address as the setup page does; this computer and the scoped pairings stay open."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import config, pairing, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.store import errors as store_errors
from spoolwarden.web import mcp_tools, slots
from spoolwarden.web.intake import IntakeApp

import enterprise_seal
from test_enterprise_fix_g3_kitapi import sm  # noqa: F401

ALLOWED, LEFT_OUT = "192.168.10.20", "192.168.1.50"                            # on the admin list, and not on it
WAYS = {"allowed": (ALLOWED, {}), "left_out": (LEFT_OUT, {}), "forged": (LEFT_OUT, {"X-Forwarded-For": ALLOWED}),
        "this_machine": ("127.0.0.1", {})}                                      # caller address and extra headers
BASE = "https://workshop-hub:8710"                                              # the Hub's own name in these tests


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("workshop-hub", ["127.0.0.1"], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})


def _policy(signin: bool, listed: bool = True) -> None:
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = signin
    pol["network"]["admin_allowlist"] = [ALLOWED + "/32"] if listed else []
    policy.save_policy(pol)


def _phone(sm) -> Starlette:
    ia = IntakeApp(mcp_tools.Tools(sm, kit_api=SimpleNamespace(), load_config=config.load), public_url=None,
                   lan_cidrs=["192.168.0.0/16"], kit_api=SimpleNamespace())

    async def hub(request):
        return {"ok": True}
    return Starlette(routes=[Route("/intake", ia.page), Route("/intake/api/hub", ia.api(hub), methods=["GET"])])


def _ask(app, way: str, method: str, path: str, **kw):
    peer, headers = WAYS[way]
    c = TestClient(app, client=(peer, 1234), base_url=BASE, raise_server_exceptions=False)
    return c.request(method, path, headers={"Origin": BASE, **headers, **kw.pop("headers", {})}, **kw)


def _setup_write(way: str, cookie: str = ""):
    page = setup_page.SetupPage(helper=lambda req: {"ok": True}, hosts=lambda: {"workshop-hub"})
    headers = {"Cookie": f"{sessions.SESSION_COOKIE}={cookie}"} if cookie else {}
    return _ask(Starlette(routes=page.routes()), way, "POST", "/setup/api/settings/alerts",
                json={"running_low_g": 111}, headers=headers)


def _device(name: str = "", **kw) -> dict:
    return {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue(name, **kw).code)}"}


@pytest.mark.parametrize("way,open_", [("allowed", True), ("left_out", False), ("forged", False), ("this_machine", True)])
def test_sign_in_off_the_phone_page_and_a_paired_device_follow_the_list(sm, way, open_):
    device = _device("test phone")
    _policy(signin=False)
    phone, api = _phone(sm), create_app(sm=sm)
    answers = [_ask(phone, way, "GET", "/intake"), _ask(phone, way, "GET", "/intake/api/hub"),
               _ask(api, way, "GET", "/api/spools", headers=device),
               _ask(api, way, "PATCH", "/api/alerts", headers=device, json={"running_low_g": 111})]
    assert [r.status_code for r in answers] == [200 if open_ else 403] * 4, [r.text[:200] for r in answers]
    if not open_:
        assert "admin IP not allowed" in answers[0].text
        assert answers[1].json() == {"error": "admin_ip_denied"}
        assert [r.json()["error"] for r in answers[2:]] == ["admin_ip_denied"] * 2


# the setup page has no exception for this computer
@pytest.mark.parametrize("way,open_", [("allowed", True), ("left_out", False), ("forged", False), ("this_machine", False)])
def test_sign_in_off_the_setup_page(way, open_):
    _policy(signin=False)
    assert ("admin_ip_denied" not in _setup_write(way).text) is open_


@pytest.mark.parametrize("way,open_", [("allowed", True), ("left_out", False), ("forged", False), ("this_machine", False)])
def test_sign_in_on_the_list_holds_as_before(sm, way, open_):
    boss = users.create_user("boss", "administrator", password="correct horse battery 9")
    tok = enterprise_seal.mint_test_session(boss, kind="browser")[0]
    device = _device("test phone")
    _policy(signin=True)
    cookie = {"Cookie": f"{sessions.SESSION_COOKIE}={tok}"}
    phone = _phone(sm)
    for path in ("/intake", "/intake/api/hub"):
        r = _ask(phone, way, "GET", path, headers=cookie)
        assert r.status_code == (200 if open_ else 403), (path, r.text[:200])
    assert ("admin_ip_denied" not in _setup_write(way, tok).text) is open_
    r = _ask(create_app(sm=sm), way, "GET", "/api/spools", headers=device)
    assert (r.status_code, r.json()["error"]) == (403, "legacy_tokens_disabled")


def test_sign_in_off_scoped_pairings_and_an_empty_list_stay_open(sm):
    station = _device("station", scope="station")
    cli, intake = _device(slots.CLI_DEVICE), _device(slots.INTAKE_DEVICE, role=pairing.WEB_ROLE)
    device = _device("test phone")
    _policy(signin=False)
    api = create_app(sm=sm)
    for headers in (station, cli, intake):
        assert "admin_ip_denied" not in _ask(api, "left_out", "GET", "/api/spools", headers=headers).text
    _policy(signin=False, listed=False)
    assert _ask(api, "left_out", "GET", "/api/spools", headers=device).status_code == 200
    assert _ask(_phone(sm), "left_out", "GET", "/intake").status_code == 200


@pytest.mark.parametrize("scope", [pairing.VIEWER_ROLE, pairing.HA_CONTROL_ROLE])
def test_sign_in_off_home_assistant_is_not_held_by_the_list(sm, scope):
    ha = _device("home assistant", scope=scope)
    _policy(signin=False)
    r = _ask(create_app(sm=sm), "left_out", "GET", "/api/spools", headers=ha)
    assert r.status_code == 200, r.text[:200]


def test_sign_in_off_a_left_out_pairing_may_still_remove_itself(sm):
    device = _device("test phone")
    _policy(signin=False)
    api = create_app(sm=sm)
    r = _ask(api, "left_out", "DELETE", "/api/pair", headers=device)
    assert r.status_code == 200, r.text[:200]
    assert _ask(api, "allowed", "GET", "/api/spools", headers=device).status_code == 401


def test_sign_in_off_a_policy_that_cannot_be_read_refuses(sm, monkeypatch):
    device = _device("test phone")
    _policy(signin=False)
    phone, api = _phone(sm), create_app(sm=sm)

    def unavailable(*_a, **_kw):
        raise store_errors.StoreUnavailable("db down")
    monkeypatch.setattr(policy, "load_policy", unavailable)
    for r in (_ask(phone, "left_out", "GET", "/intake"), _ask(phone, "left_out", "GET", "/intake/api/hub"),
              _ask(api, "left_out", "GET", "/api/spools", headers=device)):
        assert r.status_code == 503, r.text[:200]
