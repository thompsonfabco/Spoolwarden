"""Kit API authorization (findings F-004, F-005, F-009, F-032, F-033, F-034, F-056, F-060).

Every caller of the kit API with a token (an Enterprise user session, a service account, each kind of paired device)
reaches one role decision, api._rbac_denied; user sessions are always checked, paired devices while multi-user login
or RBAC is on, with the role the policy's `devices` section gives their kind. Devices paired before multi-user login
are refused by default under it. The route table is walked to prove that no non-public route skips the decision.
"""
from __future__ import annotations

import asyncio
import functools
import json
import re
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import cli, config, modules, pairing, helper as setup_helper
from spoolwarden.helper import access as helper_access, ops_enterprise_policy
from spoolwarden.api import create_app
from spoolwarden.api import middleware as api
from spoolwarden.enterprise import policy, rbac, service_accounts, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store.errors import ConstraintViolation
from spoolwarden.spoolman import Spoolman
from spoolwarden.web import slots
from spoolwarden.web.slots import CLI_DEVICE, INTAKE_DEVICE

ADMIN_PW, OP_PW, VIEW_PW = "Tq7-zebra-lantern-91", "Mv2-copper-meadow-38", "Kx4-orchid-harbor-52"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)


@pytest.fixture
def sm(spoolman_url):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _toggles(**on) -> None:
    pol = policy.load_policy()
    pol["toggles"].update(on)
    policy.save_policy(pol)


def _device_roles(**roles) -> None:
    pol = policy.load_policy()
    pol["devices"].update(roles)
    policy.save_policy(pol)


def _device(name: str = "", **kw) -> str:
    return pairing.redeem_code(pairing.issue(name, **kw).code)


def _user_token(username: str, role: str, password: str) -> str:
    u = users.create_user(username, role, password=password)
    return enterprise_seal.mint_test_session(u, kind="client")[0]


def _login(c, username: str, password: str) -> str:
    r = c.post("/api/auth/login", json={"username": username, "password": password, "client": "pc-sync"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


# ---------- F-004 / I1: user sessions are role-checked whatever the toggles ----------

def test_a_viewer_token_is_refused_writes_with_the_default_toggles(sm):
    """Reviewer A's and B's proof: a viewer's login token reached spool and printer writes with the toggles at their
    defaults (Spoolman's 404 and module_off 409 came from the handlers)."""
    users.create_user("vu", "viewer", password=VIEW_PW)
    users.create_user("op", "operator", password=OP_PW)
    t = policy.get_toggles()
    assert (t["multiuser_login"], t["rbac"]) == (False, False)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    h = _h(_login(c, "vu", VIEW_PW))
    r = c.patch("/api/spools/1", headers=h, json={"remaining_weight": 500})
    assert r.status_code == 403 and r.json()["message"] == "permission denied: spools.inventory required", r.text
    r = c.delete("/api/printers/nosuch", headers=h)
    assert r.status_code == 403 and "printers.manage" in r.json()["message"], r.text
    assert c.get("/api/spools", headers=h).status_code == 200          # a viewer still reads
    op = _h(_login(c, "op", OP_PW))
    assert c.patch("/api/spools/1", headers=op, json={"remaining_weight": 500}).status_code == 404  # the handler's
    assert c.patch("/api/spools/1", json={"remaining_weight": 500}).status_code == 401


# ---------- F-005 / I2: devices paired before multi-user login ----------

def test_legacy_device_tokens_are_blocked_by_default_under_multi_user_login(sm):
    """Reviewer A's proof: with multi-user login, RBAC and MFA on and the policy otherwise at its defaults, a phone
    paired before reached PATCH /api/spools/1 (404) and /api/auth/me (200)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    dev = _device()
    assert policy.DEFAULTS["toggles"]["allow_legacy_device_tokens"] is False
    _toggles(multiuser_login=True, rbac=True, mfa_enabled=True, mfa_require_admins=True, mfa_require_all_local=True)
    assert policy.get_toggles()["allow_legacy_device_tokens"] is False
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    r = c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 500})
    assert r.status_code == 403 and r.json()["error"] == "legacy_tokens_disabled", r.text
    assert c.get("/api/auth/me", headers=_h(dev)).status_code == 403
    r = c.delete("/api/pair", headers=_h(dev))
    assert r.status_code == 403 and r.json()["error"] == "legacy_tokens_disabled", r.text
    assert pairing.check(dev)


def _assert_self_unpair(c, dev, other):
    other_id = pairing.check(other)
    assert other_id and other_id != pairing.check(dev)
    target = {"id": other_id, "device_id": other_id}
    r = c.request("DELETE", "/api/pair", headers=_h(dev), params=target, json=target)
    assert r.status_code == 200 and r.json() == {"revoked": True}, r.text
    assert c.get("/api/spools", headers=_h(dev)).status_code == 401
    assert pairing.check(other) == other_id
    assert c.get("/api/spools", headers=_h(other)).status_code == 200


def test_an_allowed_legacy_device_gets_the_policy_role_least_by_default(sm):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    dev = _device()
    other = _device("Other phone")
    _toggles(multiuser_login=True, rbac=True, allow_legacy_device_tokens=True)
    assert policy.load_policy()["devices"]["legacy_role"] == "device"
    cfg = config.load()
    config.save({**cfg, "modules": {**cfg["modules"], "presets": True}})
    on = modules.enabled(config.load())
    assert "presets" in on
    c = TestClient(create_app(sm=sm, enabled_modules=on), raise_server_exceptions=False)
    assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 500}).status_code == 404  # the phone app's
    unpaired_sync = c.get("/api/sync/state", headers=_h(dev))
    assert unpaired_sync.status_code == 401 and unpaired_sync.json()["error"] == "pc_repair_required"
    pc = _device(scope=pairing.PC_SYNC_SCOPE)
    sync_user = _user_token("paired-sync", "sync", OP_PW)
    paired_sync = c.get("/api/sync/state", headers={**_h(sync_user), "X-Spoolwarden-PC": pc})
    assert paired_sync.status_code == 200, paired_sync.text
    assert paired_sync.json()["you"] == pairing.check(pc)
    _assert_self_unpair(c, dev, other)
    _device_roles(legacy_role="viewer")
    assert c.patch("/api/spools/1", headers=_h(other), json={"remaining_weight": 500}).status_code == 403


@pytest.mark.parametrize("toggles", [{"rbac": True}, {"multiuser_login": True, "allow_legacy_device_tokens": True}],
                         ids=["rbac", "multiuser"])
def test_an_allowed_legacy_device_with_an_admin_role_meets_the_admin_allow_list(sm, monkeypatch, toggles):
    """No device kind may hold an administrator-class role (policy.NO_ADMIN_DEVICE_ROLE_KEYS, all seven): the store
    refuses legacy_role=administrator (policy.device_role_not_admin), and a legacy device whose role reads
    administrator-class anyway is refused at use, before the allow-list."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    dev = _device()
    _toggles(**toggles)
    # save_policy refuses with PolicyError (its callers' one error); the store's trigger is the cause
    with pytest.raises(policy.PolicyError, match="device role cannot be administrator-class") as refused:
        _device_roles(legacy_role="administrator")
    assert isinstance(refused.value.__cause__, ConstraintViolation), repr(refused.value.__cause__)
    assert policy.load_policy()["devices"]["legacy_role"] != "administrator"
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.99.0.0/16"]
    policy.save_policy(pol)
    held = policy.load_policy()["devices"]["legacy_role"]
    real = rbac.is_admin_role
    monkeypatch.setattr(rbac, "is_admin_role", lambda rid, **kw: rid == held or real(rid, **kw))
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    r = c.get("/api/spools", headers=_h(dev))
    assert r.status_code == 403 and r.json()["error"] == "forbidden", r.text
    r = c.delete("/api/pair", headers=_h(dev))
    assert r.status_code == 403 and r.json()["error"] == "forbidden", r.text
    assert "administrator-class" in r.json()["message"], r.text
    assert pairing.check(dev)


def test_rbac_alone_checks_a_paired_phone_against_its_role(sm):
    """With RBAC on (multi-user login off) a paired phone is not blocked: it keeps the phone app's calls under the
    default role and is held to it (the refuter's six phone calls answered 403 under the `sync` default)."""
    dev = _device("Pixel")
    other = _device("Other phone")
    _toggles(rbac=True)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    for method, path, body in (("GET", "/api/printers", None), ("PATCH", "/api/spools/1", {"remaining_weight": 1}),
                               ("POST", "/api/printers/1/slots/A1/load", {"spool_id": 1}),
                               ("POST", "/api/intake/add", {"items": []}), ("GET", "/api/events", None),
                               ("GET", "/api/storage", None)):
        r = c.request(method, path, headers=_h(dev), json=body)
        assert r.status_code not in (401, 403), (method, path, r.status_code, r.text)
    # the Security settings need system.settings, which the phone's role does not hold
    r = c.get("/api/security", headers=_h(dev))
    assert r.status_code == 403 and "system.settings required" in r.text, (r.status_code, r.text)
    _assert_self_unpair(c, dev, other)


# ---------- F-009 / I3: web unit, intake, station and command-line tokens; the connector ----------

def test_a_web_unit_token_is_held_to_its_role(sm):
    """Reviewer A's test: multi-user on, legacy off, the web unit's token, POST /api/printers/{id}/command answers 403
    under a role without printers.control (it reached the printer routes with no role check before)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True, allow_legacy_device_tokens=False)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    r = c.post("/api/printers/lab1/command", headers=_h(web), json={"action": "pause"})
    assert r.status_code != 403, r.text                     # its default role may command a printer (its job)
    _device_roles(web_role="viewer")
    r = c.post("/api/printers/lab1/command", headers=_h(web), json={"action": "pause"})
    assert r.status_code == 403 and r.json()["message"] == "permission denied: printers.control required", r.text


def test_a_web_unit_without_the_alerts_right_is_told_the_cure(sm, caplog, monkeypatch):
    """B9: the 403 on the web unit's own routes and a Hub warning name the missing right and how to put it back."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True)
    _device_roles(web_role="operator")
    monkeypatch.setattr(api, "_web_right_warned", [None])
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    cure = "sudo spoolwarden enterprise devices --role web=device-web"
    for path in ("/api/push/web/subs", "/api/push/web/recipients", "/api/oauth/web/state", "/api/web/station/info"):
        r = c.post(path, headers=_h(web), json={})
        assert r.status_code == 403, (path, r.text)
        message = r.json()["message"]
        assert message.startswith("permission denied: devices.alerts required") and cure in message, message
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and cure in r.getMessage()]
    assert len(warned) == 1 and "devices.alerts" in warned[0], warned     # once, however often the unit asks


class _ClientKit(slots.KitApi):
    """The connector's kit API client, answering through a TestClient of the kit app instead of the network."""

    def __init__(self, client: TestClient, token: str):
        super().__init__("https://127.0.0.1:1")
        self.client, self.tok = client, token

    def _call(self, method, path, body=None, headers=None, *, bearer=None):
        # as KitApi._call: a signed-in user's own session token goes instead of the pairing's
        r = self.client.request(method, path, json=body, headers={**_h(bearer or self.tok), **(headers or {})})
        if r.status_code >= 400:
            err = r.json()
            raise slots.SlotError(err.get("message") or "refused", code=err.get("error"), http=r.status_code)
        return r.json()


def test_the_connectors_writes_carry_the_web_units_role(sm):
    """The connector (web unit) writes through the web unit's token: its printer slot tool is refused once the web
    unit's role has no printer rights (before, the token reached the printer routes whatever the policy said)."""
    from spoolwarden.web import mcp_tools
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True)
    _device_roles(web_role="sync")
    c = TestClient(create_app(sm=sm, enabled_modules=frozenset({"enterprise", "presets"})), raise_server_exceptions=False)
    tools = mcp_tools.Tools(sm, kit_api=_ClientKit(c, web), kit_writes=True,
                            load_config=lambda: {"modules": {"enterprise": True, "printers": True, "presets": True}})
    with pytest.raises(slots.SlotError) as e:
        tools.printer_set_slot(1, "1", dry_run=True)
    assert e.value.http == 403 and "printers.manage" in str(e.value)
    with pytest.raises(slots.SlotError) as e:
        tools.add_filaments_to_line("Brand Line", [1])
    assert e.value.http == 403 and "presets.manage" in str(e.value)


@pytest.mark.parametrize("path,body", [("/api/web/add", {"items": [], "by": "page"}), ("/api/web/open", {"spool": 1, "by": "page"})])
def test_with_a_sign_in_the_hub_neither_adds_nor_opens_for_the_web_unit(sm, monkeypatch, path, body):
    """Through the whole Hub. The gate is told that the mode is HOME, so that the sign-in alone has to refuse."""
    import sys
    from spoolwarden import datastore_mode
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True)
    real, asked = datastore_mode.read_mode, []  # the mode record, and the gate's questions for it

    def read_mode():
        if sys._getframe(1).f_code.co_name != "_web_save_may":
            return real()
        asked.append(path)
        return datastore_mode.Record(mode=datastore_mode.HOME)
    monkeypatch.setattr(datastore_mode, "read_mode", read_mode)
    cfg = config.load_raw()
    config.save({**cfg, "modules": {**cfg["modules"], "web": True}, "web": {"public_url": "https://filament.example.test"}})
    c = TestClient(create_app(sm=sm), client=("127.0.0.1", 50000), raise_server_exceptions=False)
    r = c.post(path, headers=_h(web), json=body)
    assert asked and r.status_code == 403, r.text
    assert r.json()["message"] == "the web unit's token is for the web unit's routes only"


def test_station_cli_and_intake_tokens_get_roles_not_exemptions(sm):
    """With legacy tokens off they were exempt and unchecked: a station or the command line could write spools."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    station = _device("station", scope="station")
    cli_tok = _device(CLI_DEVICE)
    intake = _device(INTAKE_DEVICE, role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    assert c.get("/api/printers", headers=_h(cli_tok)).status_code not in (401, 403)
    r = c.post("/api/printers/1/command", headers=_h(cli_tok), json={"action": "pause"})    # the CLI never commands
    assert r.status_code == 403 and "printers.control" in r.json()["message"], r.text
    assert c.post("/api/station/save", headers=_h(station), json={}).status_code != 403
    _device_roles(station_role="viewer")
    r = c.post("/api/station/save", headers=_h(station), json={})
    assert r.status_code == 403 and "devices.stations" in r.json()["message"], r.text
    assert c.patch("/api/alerts", headers=_h(intake), json={}).status_code != 403    # its own settings
    _device_roles(intake_role="viewer")
    assert c.patch("/api/alerts", headers=_h(intake), json={}).status_code == 403


def test_module_off_devices_never_reach_the_role_decision(sm, monkeypatch):
    config.save({"placement": {"box_count": 2}, "modules": {}})
    called = []
    monkeypatch.setattr(api, "_rbac_denied", lambda *a: called.append(a))
    dev = _device()
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    assert c.get("/api/spools", headers=_h(dev)).status_code == 200
    assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1}).status_code == 404
    assert called == []


# ---------- the route table: every non-public route reaches the decision for every caller ----------

# Routes available before authentication.
PUBLIC = {("GET", "/api/info"), ("GET", "/api/ready"),
          ("POST", "/api/pair"), ("POST", "/api/auth/login"), ("POST", "/api/auth/exchange"),
          ("POST", "/api/auth/mfa/verify"),             # the second step of a login: no session yet
          # the one sign-in engine's generic steps (any registered provider): login and mfa/verify for every factor
          ("POST", "/api/auth/factor/begin"), ("POST", "/api/auth/factor/verify"),
          # the policy's first factors, the same list /api/info publishes; a session only adds its own account's
          ("GET", "/api/auth/factors/available"),
          ("POST", "/api/station/pair-request"), ("GET", "/api/station/pair-request/{request_id}"),
          ("POST", "/api/station/pair-request/{request_id}/reveal"),     # a station with no token yet
          # SAML sign-in, the setup page's routes (enterprise_tab.auth_routes) under its own guard: no session yet
          ("GET", "/api/auth/saml/metadata"), ("POST", "/api/auth/saml/acs"), ("GET", "/api/auth/saml/slo"),
          ("POST", "/api/auth/saml/slo")}
# refusals made before the role decision, by a token's scope list (station, web unit, Home Assistant, web-only routes)
GATE_ERRORS = {"forbidden", "public_printer_changes_off"}


def _example(template: str) -> str:
    return re.sub(r"\{\w+(:\w+)?\}", "1", template)


def _callers() -> dict[str, str | None]:
    users_tok = {role: _user_token(f"u_{role}", role, pw) for role, pw in
                 (("viewer", VIEW_PW), ("operator", OP_PW), ("administrator", ADMIN_PW))}
    return {
        "anonymous": None,
        **{f"user:{r}": t for r, t in users_tok.items()},
        "service": service_accounts.create_service_account("bot", "operator", expires_in_days=30)[0],
        "legacy": _device(),
        "web": _device("web (MCP)", role=pairing.WEB_ROLE),
        "intake": _device(INTAKE_DEVICE, role=pairing.WEB_ROLE),
        "station": _device("station", scope="station"),
        "cli": _device(CLI_DEVICE),
        "ha-viewer": _device("ha", role=pairing.VIEWER_ROLE),
        "ha-control": _device("ha2", role=pairing.HA_CONTROL_ROLE),
    }


def _walk(sm, monkeypatch, callers: dict, *, paired_sync_only: bool = False) -> tuple[list, list]:
    """Every (method, route) of the kit API with every caller, the decision stubbed to record and refuse. Returns the
    (caller, method, route) that reached the decision and those a handler answered without it."""
    app = create_app(sm=sm)
    seen: list = []

    def decide(user, method, path):
        seen.append((user.get("type") or "user", method, path))
        return "recorded"
    monkeypatch.setattr(api, "_rbac_denied", decide)
    c = TestClient(app, raise_server_exceptions=False)
    routes = sorted({(m, r.path) for r in app.routes if isinstance(r, Route) and r.path.startswith("/api/")
                     for m in (r.methods or ()) if m != "HEAD"})
    assert len(routes) > 100
    consulted, bypassed = [], []
    device_callers = {"legacy", "web", "intake", "station", "cli", "ha-viewer", "ha-control"}
    sync_routes = set(_calls(PC_SYNC_CALLS))
    for name, tok in callers.items():
        for method, template in routes:
            if (method, template) in PUBLIC:
                continue
            # mapped to a permission (the session's own /api/auth/* routes are allowed to every signed-in caller)
            assert template.startswith("/api/auth/") or rbac.route_permission(method, _example(template)), template
            seen.clear()
            r = c.request(method, _example(template), headers=_h(tok) if tok else {})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if paired_sync_only and name in device_callers and (method, template) in sync_routes:
                assert not seen and (r.status_code, body.get("error")) == (401, "pc_repair_required"), (
                    name, method, template, r.status_code,
                )
            elif seen:
                assert r.status_code == 403 and body.get("message") == "permission denied: recorded required", \
                    (name, method, template, r.status_code)
                consulted.append((name, method, template))
            elif tok is None:
                assert r.status_code == 401, (method, template, r.status_code)
            elif not (r.status_code == 403 and body.get("error") in GATE_ERRORS):
                bypassed.append((name, method, template, r.status_code, body.get("error")))
    return consulted, bypassed


def test_every_route_reaches_the_role_decision_for_every_caller(sm, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    callers = _callers()
    _toggles(multiuser_login=True, rbac=True, allow_legacy_device_tokens=True)
    consulted, bypassed = _walk(sm, monkeypatch, callers, paired_sync_only=True)
    assert bypassed == [], bypassed
    by = {name: {(m, t) for n, m, t in consulted if n == name} for name in callers}
    every = {(m, t) for _, m, t in consulted}
    # user sessions and service accounts: every non-public route but the web unit's own
    web_only = {(m, t) for m, t in every if t.startswith(api.WEB_ONLY_PREFIX) or t in api.WEB_ONLY_PATHS}
    for name in ("user:viewer", "user:operator", "user:administrator", "service"):
        assert by[name] == every - web_only, name
    for name in ("legacy", "cli"):
        assert by[name] == every - web_only - set(_calls(PC_SYNC_CALLS)), name
    # the web unit: its own routes, but printer changes from the public address are off here
    assert by["web"] == {(m, t) for m, t in every
                         if (api._web_may(m, _example(t)) or api._enterprise_web_may(m, _example(t)))
                         and not api._printer_write(m, _example(t))}
    assert by["station"] == {(m, t) for m, t in every if t.startswith(api.STATION_PREFIX)}
    assert by["ha-viewer"] and by["ha-control"] > by["ha-viewer"]
    assert by["intake"] > by["web"]


def test_with_the_default_toggles_user_sessions_still_reach_the_decision(sm, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    callers = {k: v for k, v in _callers().items() if k.startswith("user:") or k in ("service", "legacy", "web")}
    consulted, bypassed = _walk(sm, monkeypatch, callers)
    assert bypassed == [], bypassed
    assert {n for n, _, _ in consulted} == set(callers)


def test_the_real_decision_refuses_a_viewer_on_every_write_route(sm):
    """No stub: a viewer session gets 403 from the decision on every non-public write of the kit API."""
    tok = _user_token("vw", "viewer", VIEW_PW)
    app = create_app(sm=sm)
    c = TestClient(app, raise_server_exceptions=False)
    writes = sorted({(m, r.path) for r in app.routes if isinstance(r, Route) and r.path.startswith("/api/")
                     for m in (r.methods or ()) if m in ("POST", "PUT", "PATCH", "DELETE")} - PUBLIC)
    let_through = []
    for method, template in writes:
        if template.startswith("/api/auth/") or template.startswith(api.WEB_ONLY_PREFIX) or template in api.WEB_ONLY_PATHS:
            continue
        r = c.request(method, _example(template), headers=_h(tok))
        if not (r.status_code == 403 and r.json().get("message", "").startswith("permission denied:")):
            let_through.append((method, template, r.status_code))
    assert let_through == []


# ---------- F-032, F-033, F-034: the route keys ----------

@pytest.mark.parametrize(("method", "path", "expected"), [
    ("POST", "/api/printers/camera-lab/command", ("printers.control", rbac.RW)),
    ("POST", "/api/printers/lab1/command", ("printers.control", rbac.RW)),
    ("DELETE", "/api/printers/camera-lab", ("printers.manage", rbac.RW)),
    ("DELETE", "/api/printers/camera-bay", ("printers.manage", rbac.RW)),
    ("DELETE", "/api/printers/lab1", ("printers.manage", rbac.RW)),
    ("DELETE", "/api/printers/stopwatch", ("printers.manage", rbac.RW)),
    ("PATCH", "/api/printers/slots-room", ("printers.manage", rbac.RW)),
    ("GET", "/api/printers/stopwatch/camera.mjpeg", ("printers.camera", rbac.RO)),
    ("GET", "/api/printers/lab1/camera/index.m3u8", ("printers.camera", rbac.RO)),
    ("POST", "/api/printers/camera-lab/slots/A1/load", ("printers.slots", rbac.RW)),
    ("POST", "/api/printers/lab1/auto/choose", ("printers.slots", rbac.RW)),
    ("POST", "/intake/api/printers/camera-lab/command", ("printers.control", rbac.RW)),
    ("DELETE", "/setup/api/printers/camera-lab", ("printers.manage", rbac.RW)),
    ("POST", "/api/profiles/lines", ("presets.manage", rbac.RW)),
    ("POST", "/api/profiles/updates/accept", ("presets.manage", rbac.RW)),
    ("POST", "/api/profiles/restore-deleted", ("presets.manage", rbac.RW)),
    ("PATCH", "/api/profiles/lines/l1", ("presets.manage", rbac.RW)),
    ("POST", "/api/profiles/build", ("presets.manage", rbac.RW)),
    ("POST", "/api/profiles/propose", ("presets.manage", rbac.RW)),
    ("POST", "/api/sync/heartbeat", ("presets.sync", rbac.RW)),
    ("GET", "/api/sync/state", ("presets.sync", rbac.RO)),
    ("POST", "/setup/api/flash/provision", ("devices.readers", rbac.RW)),
    ("POST", "/setup/api/flash/server", ("devices.flash", rbac.RW)),
    ("POST", "/setup/api/languages/de/install", ("system.settings", rbac.RW)),
    ("POST", "/setup/api/languages/de/remove", ("system.settings", rbac.RW)),
    ("GET", "/setup/api/languages", ("spools.inventory", rbac.RO)),
    ("POST", "/setup/api/job/log", ("system.logs", rbac.RW)),
])
def test_route_keys(method, path, expected):
    assert rbac.route_permission(method, path) == expected


def test_the_sync_role_keeps_the_pc_sync_and_loses_preset_writes(sm):
    """The sync role retains single-user service access within its permissions and current PC ownership."""
    from spoolwarden.profiles import builds
    tok, _ = service_accounts.create_service_account("pc", "sync", expires_in_days=30)
    # a service account is checked against the caller's address: a real one, not the test client's host name
    cfg = config.load()
    config.save({**cfg, "modules": {**cfg["modules"], "presets": True}})
    on = modules.enabled(config.load())
    assert "presets" in on
    c = TestClient(create_app(sm=sm, enabled_modules=on), raise_server_exceptions=False, client=("127.0.0.1", 50000))
    heartbeat = {"outcome": "studio_running"}
    state = c.get("/api/sync/state", headers=_h(tok))
    assert state.status_code == 200, state.text
    assert state.json()["you"].startswith("service:")
    sent = c.post("/api/sync/heartbeat", headers=_h(tok), json=heartbeat)
    assert sent.status_code == 200 and sent.json() == {"ok": True}, sent.text
    owner = pairing.check(_device(scope=pairing.PC_SYNC_SCOPE))
    builds._write_json(builds._live() / "meta.json", {"owner": owner})
    foreign = c.post("/api/sync/heartbeat", headers=_h(tok), json=heartbeat)
    assert foreign.status_code == 409 and foreign.json()["error"] == "other_pc"
    users.create_user("sync-mode-admin", "administrator", password=ADMIN_PW)
    _toggles(multiuser_login=True)
    missing_user = c.get("/api/sync/state", headers=_h(tok))
    assert missing_user.status_code == 401 and missing_user.json()["error"] == "pc_login_required"
    for path in ("/api/profiles/lines", "/api/profiles/updates/accept", "/api/profiles/restore-deleted"):
        r = c.post(path, headers=_h(tok), json={})
        assert r.status_code == 403 and "presets.manage" in r.json()["message"], (path, r.text)


def test_the_whole_job_log_is_redacted_for_an_enterprise_user(monkeypatch, tmp_path):
    from spoolwarden.setup_console import jobs
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    p = setup_helper.job_log()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(setup_helper.header("apply") + "\nOK   printer at 192.168.1.57\n\n==> finished (exit 0)\n",
                 encoding="utf-8", newline="\n")
    page = SimpleNamespace(guard=lambda fn, write=False: fn, _helper=None, audit=None)
    read_whole = next(fn for path, fn, method in jobs.routes(page) if path == "/job/log")
    code_holder = asyncio.run(read_whole(SimpleNamespace(state=SimpleNamespace()), {"from": 0}))
    assert code_holder["redacted"] is False and "192.168.1.57" in code_holder["text"]
    user = asyncio.run(read_whole(SimpleNamespace(state=SimpleNamespace(enterprise_user={"role": "operator"})),
                                  {"from": 0}))
    assert user["redacted"] is True and "192.168.1.57" not in user["text"] and "printer at" in user["text"]


# ---------- F-056, F-060: the phone web app's checks ----------

def _intake_app(sm):
    from spoolwarden.web import mcp_tools
    from spoolwarden.web.intake import IntakeApp
    tools = mcp_tools.Tools(sm, kit_api=SimpleNamespace(), load_config=config.load)
    ia = IntakeApp(tools, public_url=None, lan_cidrs=[], kit_api=SimpleNamespace())

    async def hub(request):
        return {"ok": True}
    return Starlette(routes=[Route("/intake/api/hub", ia.api(hub))])


def _asgi_get(app, path: str, root_path: str, cookie: str) -> int:
    sent: list = []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "root_path": root_path, "query_string": b"",
             "headers": [(b"host", b"127.0.0.1"), (b"cookie", f"{sessions.SESSION_COOKIE}={cookie}".encode())],
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 80)}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    asyncio.run(app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def test_the_phone_web_app_checks_the_routed_path_and_refuses_a_root_path_mismatch(sm):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tok = enterprise_seal.mint_test_session(boss, kind="browser")[0]
    _toggles(multiuser_login=True)
    app = _intake_app(sm)
    assert _asgi_get(app, "/filament/intake/api/hub", "/filament", tok) == 200
    assert _asgi_get(app, "/intake/api/hub", "/filament", tok) == 403          # the path is not under its root


def test_the_phone_web_app_refuses_a_session_whose_user_cannot_be_read(sm, monkeypatch):
    """A session whose user cannot be read never becomes a user: with the store down the read raises
    StoreUnavailable (answered 503 ent_db_unavailable, never 401 and never a user)."""
    from spoolwarden.enterprise.store import errors as store_errors
    from spoolwarden.web import mcp_tools
    from spoolwarden.web.intake import IntakeApp
    op = users.create_user("op", "operator", password=OP_PW)
    tok = enterprise_seal.mint_test_session(op, kind="browser")[0]
    req = SimpleNamespace(cookies={sessions.SESSION_COOKIE: tok})
    ia = IntakeApp(mcp_tools.Tools(sm, kit_api=SimpleNamespace(), load_config=config.load), public_url=None,
                   lan_cidrs=[], kit_api=SimpleNamespace())
    assert ia._session_user(req)["role"] == "operator"

    def unavailable(*_a, **_kw):
        raise store_errors.StoreUnavailable("db down")
    monkeypatch.setattr("spoolwarden.enterprise.store.get", unavailable)
    with pytest.raises(store_errors.StoreUnavailable):
        ia._session_user(req)


# ---------- the setting: policy, setup page section, command line ----------

def test_the_devices_policy_section_round_trips_and_refuses_a_bad_role_id():
    pol = policy.load_policy()
    assert pol["devices"] == {"legacy_role": "device", "web_role": "device-web", "intake_role": "device-intake",
                              "station_role": "device-station", "cli_role": "device-cli", "ha_role": "device-ha",
                              "reader_role": "device-reader"}      # E14: a Printer Station reader's calls
    pol["devices"]["legacy_role"] = "operator"
    policy.save_policy(pol)
    assert policy.load_policy()["devices"]["legacy_role"] == "operator"
    pol["devices"]["web_role"] = "bad role!"
    with pytest.raises(policy.PolicyError):
        policy.save_policy(pol)
    for rid, role in rbac.DEVICE_ROLES.items():
        assert rbac.get_role(rid) == role
    assert not any(rbac.allows(rid, fn, rbac.RO) for rid in rbac.DEVICE_ROLES
                   for fn in ("enterprise.users", "enterprise.toggles", "devices.paired", "system.backups"))
    assert not rbac.allows("device-station", "printers.manage", rbac.RW)       # a station cannot delete printers
    assert all(r["id"] not in rbac.DEVICE_ROLES for r in rbac.list_roles())
    with pytest.raises(rbac.RoleError):
        rbac.create_role("device-web", "Mine")


def test_the_setup_page_saves_the_devices_section_through_the_helper(monkeypatch):
    monkeypatch.setattr(ops_enterprise_policy, "_helper_event", lambda *a, **k: None)
    # a new policy keeps administrators local, and a save needs a local administrator for that
    users.create_user("boss", "administrator", password=ADMIN_PW)
    saved = ops_enterprise_policy._enterprise_policy_set({"devices": {"legacy_role": "viewer"}})
    assert saved["policy"]["devices"]["legacy_role"] == "viewer"
    assert policy.load_policy()["devices"]["legacy_role"] == "viewer"
    assert "devices" in helper_access._SECURITY_CRITICAL_SECTIONS


def test_the_command_line_shows_and_sets_the_device_settings(capsys, monkeypatch):
    assert cli.main(["enterprise", "devices"]) == 0
    out = capsys.readouterr().out
    assert "blocked" in out and "legacy: role device" in out
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli.main(["enterprise", "devices", "--legacy", "allow", "--role", "legacy=viewer",
                     "--role", "station=device-station"]) == 0
    pol = policy.load_policy()
    assert pol["toggles"]["allow_legacy_device_tokens"] is True and pol["devices"]["legacy_role"] == "viewer"
    assert cli.main(["enterprise", "devices", "--role", "legacy=nosuchrole"]) == 1
    assert cli.main(["enterprise", "devices", "--role", "phone=viewer"]) == 2
    assert policy.load_policy()["devices"]["legacy_role"] == "viewer"


# ---------- I3: approving the connector needs an administrator under multi-user login ----------

def test_approving_the_connector_needs_an_administrator_under_multi_user_login(tmp_path):
    pytest.importorskip("mcp")
    from urllib.parse import parse_qs, urlparse

    from spoolwarden.web import auth
    public, origin, home = "https://mcp.example.test/filament", "https://mcp.example.test", ("192.168.1.20", 50000)
    passfile = tmp_path / "web_passphrase"
    passfile.write_text(auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    store = auth.Store(tmp_path / "web" / "oauth.json")
    asked: list = []

    def admin_check(username, password, code, client):
        asked.append((username, password, code, client))
        return None if (username, password) == ("boss", ADMIN_PW) else "signin_admin_wrong"
    routes = auth.login_routes(store, public, passfile, lan_cidrs=["192.168.1.0/24"], lockout=auth.Lockout(),
                               admin_required=lambda: True, admin_check=admin_check)
    c = TestClient(Starlette(routes=routes), client=home)

    def pending() -> str:
        rid = auth.secrets.token_urlsafe(8)
        store.pending[rid] = {"t": auth.time.time(), "client_id": "cid", "client_name": "Connector",
                              "params": {"code_challenge": "x", "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                         "redirect_uri_provided_explicitly": True, "state": "s", "scopes": ["filament"]}}
        return rid
    rid = pending()
    page = c.get("/login", params={"req": rid})
    assert page.status_code == 200 and "name=admin_username" in page.text and "name=admin_password" in page.text
    r = c.post("/login", data={"req": rid, "passphrase": "correct horse battery"}, headers={"Origin": origin},
               follow_redirects=False)
    assert r.status_code == 401 and rid in store.pending                 # the passphrase alone approves nothing
    r = c.post("/login", data={"req": rid, "passphrase": "correct horse battery", "admin_username": "boss",
                               "admin_password": ADMIN_PW, "admin_code": "123456"}, headers={"Origin": origin},
               follow_redirects=False)
    assert r.status_code == 302 and "code" in parse_qs(urlparse(r.headers["location"]).query)
    assert asked[-1] == ("boss", ADMIN_PW, "123456", home[0])        # the browser's address goes with it
    no_check = auth.login_routes(store, public, passfile, lan_cidrs=["192.168.1.0/24"], lockout=auth.Lockout(),
                                 admin_required=lambda: True)
    rid = pending()
    r = TestClient(Starlette(routes=no_check), client=home).post(
        "/login", data={"req": rid, "passphrase": "correct horse battery", "admin_username": "boss",
                        "admin_password": ADMIN_PW}, headers={"Origin": origin}, follow_redirects=False)
    assert r.status_code == 401                                          # nothing to check with: refused


def test_the_hub_checks_the_approving_administrator(sm, spoolman_url):
    """web.app.hub_admin_check against the kit API itself: an administrator passes, an operator and a wrong password
    do not, and the Hub session it opened is ended."""
    pytest.importorskip("mcp")
    from fakes import serving

    from spoolwarden.web import app as web_app
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("op", "operator", password=OP_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    running = serving.start(create_app(sm=sm), proxy_headers=False, forwarded_allow_ips="")   # as __main__ serves it
    try:
        kit = SimpleNamespace(base=running.url.rstrip("/"), _ctx=lambda: None, _token=lambda: web)
        check = functools.partial(web_app.hub_admin_check, lambda: kit)
        assert check("boss", ADMIN_PW, "", "192.168.1.20") is None
        assert check("op", OP_PW, "", "192.168.1.20") == "signin_admin_not_admin"
        assert check("boss", "wrong-password-123", "", "192.168.1.20") == "signin_admin_wrong"
        assert sessions.list_sessions() == []
        # the admin allow-list is held to the approving browser, not to the web unit's loopback connection
        pol = policy.load_policy()
        pol["network"]["admin_allowlist"] = ["10.9.9.0/24"]
        policy.save_policy(pol)
        # F-030: a refused address gets the wrong-password result, so the refusal cannot show the password was right
        assert check("boss", "wrong-password-123", "", "203.0.113.9") == "signin_admin_wrong"
        assert check("boss", ADMIN_PW, "", "203.0.113.9") == "signin_admin_wrong"
        assert check("boss", ADMIN_PW, "", "10.9.9.5") is None
        # only the web unit's own token makes the loopback a proxy hop: a phone's token does not
        phone_tok = _device("phone")
        phone = SimpleNamespace(base=kit.base, _ctx=lambda: None, _token=lambda: phone_tok)
        assert web_app.hub_admin_check(lambda: phone, "boss", ADMIN_PW, "", "10.9.9.5") == "signin_admin_wrong"
        assert sessions.list_sessions() == []
    finally:
        running.stop()
    assert web_app.enterprise_login_required() is False
    _toggles(multiuser_login=True)
    assert web_app.enterprise_login_required() is True
    config.save({"placement": {"box_count": 2}, "modules": {}})
    assert modules.enabled(config.load()) == frozenset() and web_app.enterprise_login_required() is False


# ---------- each device's default role allows exactly what that device's client calls ----------

# Read from each client's code: android/.../net/Api.kt (the phone app), pc-sync/sw_sync/client.py (the PC sync), the
# command line's own kit calls (cli.py, spools_cli, history_cli, klipper_cli, voice_cli), the Weigh Station
# (station/server_api.py, pair_apply.py); the web unit and the phone web app are api.WEB_ROUTES (+ HOME_WEB_ROUTES).
PHONE_CALLS = """GET /api/hub|POST /api/intake/read|POST /api/intake/retry/1|POST /api/intake/add|GET /api/intake/history
GET /api/intake/history/1|GET /api/intake/history/1/photos/1|POST /api/intake/history/1/revise
POST /api/intake/history/1/apply|POST /api/intake/history/1/undo|GET /api/intake/share-corrections
GET /api/label-reader/corrections|POST /api/label-reader/corrections/1/remove|GET /api/tags/04AABBCC
POST /api/spools/1/link|PATCH /api/spools/1|GET /api/spools/1|GET /api/spools|GET /api/events|POST /api/events/1/undo
GET /api/health|GET /api/printers/1/usage|GET /api/export/usage.csv|GET /api/alerts|PATCH /api/alerts
POST /api/alerts/test|GET /api/spools/low|GET /api/voice|PATCH /api/voice|POST /api/voice/test|GET /api/filaments
GET /api/vendors|GET /api/locations|GET /api/storage|GET /api/printers|POST /api/printers|POST /api/printers/test
POST /api/printers/scan|GET /api/printers/1|PATCH /api/printers/1|DELETE /api/printers/1|POST /api/printers/1/command
GET /api/printers/1/camera/index.m3u8|GET /api/printers/1/camera.mjpeg|POST /api/printers/1/map|GET /api/printers/1/map
POST /api/printers/1/report|GET /api/printers/1/manual-map|POST /api/printers/1/manual-map/start
POST /api/printers/1/manual-map/confirm|POST /api/printers/1/manual-map/skip|POST /api/printers/1/manual-map/stop
POST /api/printers/1/manual-map/offer|POST /api/printers/1/slots/A1/load|POST /api/printers/1/slots/auto/load
POST /api/printers/1/auto/choose|POST /api/printers/1/auto/cancel|POST /api/printers/1/slots/A1/unload
POST /api/printers/1/slots/A1/clear|POST /api/usage/1/undo|GET /api/profiles/status|POST /api/sync/rebuild
GET /api/profiles/lines|GET /api/profiles/parents|GET /api/profiles/orca-parents|GET /api/profiles/updates
POST /api/profiles/updates/accept|POST /api/profiles/restore-deleted|POST /api/profiles/propose|PATCH /api/profiles/lines/1
GET /api/profiles/uncovered|POST /api/profiles/lines/1/filaments|POST /api/profiles/lines|POST /api/profiles/build
POST /api/library/local|GET /api/library/local|POST /api/library/local/form|DELETE /api/library/local/1
GET /api/spools/1/label.svg|POST /api/spools/1/return"""
PC_SYNC_CALLS = ("GET /api/sync/state|PUT /api/sync/live|PUT /api/sync/system|POST /api/sync/rebuild|GET /api/sync/build"
                 "|POST /api/sync/installed|POST /api/sync/heartbeat")
CLI_CALLS = """GET /api/printers|GET /api/printers/1|POST /api/printers/1/map|POST /api/printers/1/map/stop
GET /api/printers/1/map|GET /api/printers/1/manual-map|POST /api/printers/1/manual-map/start
POST /api/printers/1/manual-map/stop|POST /api/printers/1/manual-map/confirm|POST /api/printers/1/manual-map/skip
POST /api/printers/1/manual-map/offer|POST /api/printers/1/report|POST /api/printers/1/auto/cancel
POST /api/printers/1/slots/A1/load|POST /api/printers/1/slots/A1/unload|POST /api/printers/1/slots/A1/clear
GET /api/printers/1/usage|GET /api/spools|GET /api/spools/1|PATCH /api/spools/1|POST /api/spools/1/return
GET /api/library/local|DELETE /api/library/local/1|POST /api/library/local/form|GET /api/events|GET /api/health
GET /api/analytics|GET /api/voice|PATCH /api/voice|POST /api/voice/test"""
STATION_CALLS = ("GET /api/station/hello|GET /api/station/tag/04AABBCC|POST /api/station/recognize"
                 "|POST /api/station/save|POST /api/station/return")


def _calls(text: str) -> list[tuple[str, str]]:
    return [tuple(c.strip().split(" ", 1)) for c in text.replace("\n", "|").split("|") if c.strip()]


def _web_calls(intake: bool) -> list[tuple[str, str]]:
    routes = list(api.WEB_ROUTES) + list(api.ENTERPRISE_WEB_ROUTES) + (list(api.HOME_WEB_ROUTES) if intake else [])
    return [(m, _example(t)) for m, t in routes]


def _refused_by_role(r) -> bool:
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    return r.status_code == 401 or body.get("error") == "legacy_tokens_disabled" or (
        r.status_code == 403 and str(body.get("message", "")).startswith("permission denied"))


@pytest.mark.parametrize("toggles", [{"rbac": True}, {"multiuser_login": True, "allow_legacy_device_tokens": True}],
                         ids=["rbac", "multiuser"])
def test_every_real_call_of_each_device_passes_its_default_role(sm, toggles):
    """The refuter's 11 command-line calls and 6 phone calls answered 403 under the first default roles."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    config.save({**config.load(), "web": {"printer_changes": True}})
    devices = {
        "phone": (_device("Pixel"), _calls(PHONE_CALLS) + _calls(PC_SYNC_CALLS), [("DELETE", "/api/vendors/1")]),
        "cli": (_device(CLI_DEVICE), _calls(CLI_CALLS), [("POST", "/api/printers/1/command"), ("PATCH", "/api/alerts")]),
        "station": (_device("station", scope="station"), _calls(STATION_CALLS), [("DELETE", "/api/printers/1")]),
        "web": (_device("web (MCP)", role=pairing.WEB_ROLE), _web_calls(False), [("PATCH", "/api/spools/1")]),
        "intake": (_device(INTAKE_DEVICE, role=pairing.WEB_ROLE), _web_calls(True), [("DELETE", "/api/pair")]),
        "ha": (_device("ha", role=pairing.HA_CONTROL_ROLE),
               [(m, _example(t)) for m, t in sorted(api.HA_CONTROL_ROUTES) if t not in ("/api/info", "/api/ready")],
               [("DELETE", "/api/printers/1")]),
    }
    _toggles(**toggles)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    refused, let_through = [], []
    multiuser = toggles.get("multiuser_login", False)
    sync_routes = set(_calls(PC_SYNC_CALLS))
    pc = _device(scope=pairing.PC_SYNC_SCOPE)
    sync_headers = (
        {**_h(_user_token("pc-contract", "sync", OP_PW)), "X-Spoolwarden-PC": pc} if multiuser else _h(pc)
    )
    for method, path in sorted(sync_routes):
        r = c.request(method, path, headers=sync_headers, json={} if method != "GET" else None)
        if _refused_by_role(r) or r.status_code == 405:
            refused.append(("pc", method, path, r.status_code, r.text[:80]))
    for name, (tok, calls, forbidden) in devices.items():
        for method, path in calls:
            r = c.request(method, path, headers=_h(tok), json={} if method != "GET" else None)
            if multiuser and name == "phone" and (method, path) in sync_routes:
                assert (r.status_code, r.json().get("error")) == (401, "pc_repair_required"), (method, path, r.text)
                continue
            if _refused_by_role(r) or r.status_code == 405:     # 405: the list names a method the route has not
                refused.append((name, method, path, r.status_code, r.text[:80]))
        for method, path in forbidden:
            r = c.request(method, path, headers=_h(tok), json={} if method != "GET" else None)
            if r.status_code != 403:
                let_through.append((name, method, path, r.status_code))
    assert refused == []
    assert let_through == []
    for rid in rbac.DEVICE_ROLES:                    # no device role reaches enterprise or pairing administration
        assert not any(rbac.allows(rid, fn, rbac.RO) for fn in ("enterprise.users", "enterprise.toggles",
                                                                 "enterprise.roles", "devices.paired"))


class _FakeMcp:
    def __init__(self):
        self.tools = {}

    def tool(self, name=None, description=None, annotations=None):
        def add(fn):
            self.tools[name or fn.__name__] = fn
            return fn
        return add


def test_the_connectors_spool_writes_go_through_the_hub_under_the_web_role(sm):
    """The connector's add_spools wrote Spoolman from the web unit itself, whatever the web unit's role was."""
    pytest.importorskip("mcp")
    from spoolwarden.web import mcp_tools
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    _toggles(multiuser_login=True)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    tools = mcp_tools.Tools(sm, kit_api=_ClientKit(c, web), kit_writes=True)
    fake = _FakeMcp()
    mcp_tools.register(fake, tools)
    item = mcp_tools.SpoolItem(vendor="Acme", name="PLA Grey", material="PLA", net=1000, tare=200, density=1.24,
                               count=1)
    before = len(sm.get("spool"))
    assert json.loads(asyncio.run(fake.tools["add_spools"](items=[item], dry_run=True)))["dry"] is True
    _device_roles(web_role="viewer")
    with pytest.raises(Exception) as e:
        asyncio.run(fake.tools["add_spools"](items=[item], dry_run=False))
    assert "recent.intake" in str(e.value)
    assert len(sm.get("spool")) == before                 # nothing was written


# ---------- round 3: the approval's hop goes through setup_page's one X-Forwarded-For walk; module off is base ----------

def test_the_web_unit_hop_uses_every_forwarded_line_and_unmaps_the_address(sm):
    """The hop read only the first X-Forwarded-For line itself (an earlier line chose the address) and refused an
    IPv4-mapped browser address."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.9.0.0/16"]
    policy.save_policy(pol)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False, client=("127.0.0.1", 50000))
    body = {"username": "boss", "password": ADMIN_PW, "client": "mcp-approval"}

    def login(*forwarded: str):
        return c.post("/api/auth/login", json=body,
                      headers=[(api.WEB_UNIT_HOP, web), *(("x-forwarded-for", f) for f in forwarded)])
    wrong = c.post("/api/auth/login", json={**body, "password": "wrong-password-123"},
                   headers=[(api.WEB_UNIT_HOP, web), ("x-forwarded-for", "10.9.1.1"), ("x-forwarded-for", "192.168.5.5")])
    assert wrong.status_code == 401
    r = login("10.9.1.1", "192.168.5.5")                # the last line is the hop the web unit added
    # F-030: the refusal is the wrong-password reply, status and body
    assert r.status_code == wrong.status_code and r.json() == wrong.json(), r.text
    assert login("192.168.5.5", "10.9.1.1").status_code == 200
    assert login("::ffff:10.9.1.1").status_code == 200
    r = login()                                          # a hop that names no browser
    assert r.status_code == wrong.status_code and r.json() == wrong.json(), r.text


def test_module_off_the_web_token_and_the_connector_keep_their_base_behaviour(sm):
    """Module off: the two connector routes stayed open to the web and intake tokens (400 instead of base's 403), and
    the connector wrote through the Hub instead of Spoolman."""
    pytest.importorskip("mcp")
    from spoolwarden.web import mcp_tools
    config.save({"placement": {"box_count": 2}, "modules": {}})
    web = _device("web (MCP)", role=pairing.WEB_ROLE)
    intake = _device(INTAKE_DEVICE, role=pairing.WEB_ROLE)
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    for tok in (web, intake):
        for path in ("/api/intake/add", "/api/spools/1/link"):
            r = c.post(path, headers=_h(tok), json={})
            assert r.status_code == 403 and "web unit" in r.json()["message"], (path, r.status_code, r.text)
    asked: list = []

    class _Recording(_ClientKit):
        def _call(self, method, path, body=None, headers=None, *, bearer=None):
            asked.append((method, path))
            return super()._call(method, path, body, headers, bearer=bearer)
    tools = mcp_tools.Tools(sm, kit_api=_Recording(c, web), kit_writes=True)
    fake = _FakeMcp()
    mcp_tools.register(fake, tools)
    item = mcp_tools.SpoolItem(vendor="Acme", name="PLA Grey", material="PLA", net=1000, tare=200, density=1.24,
                               count=1)
    before = len(sm.get("spool"))
    out = json.loads(asyncio.run(fake.tools["add_spools"](items=[item], dry_run=False)))
    assert len(out["spool_ids"]) == 1 and len(sm.get("spool")) == before + 1
    assert ("POST", "/api/intake/add") not in asked
