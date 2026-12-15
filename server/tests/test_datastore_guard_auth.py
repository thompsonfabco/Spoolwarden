"""DB-01-T02 T02-5 authentication and readiness lane (contract W07-W10, plan 4.6 and 4.10, addendum 3.0-3.3): sign-in
follows the database mode, not the module flag, in ENTERPRISE_PG, MIGRATING and RECOVERY_REQUIRED and in LEGACY_SPLIT
with the settings lost; break-glass gives no network answer in those modes; the mode is on the Checks row, /api/health
and the web unit's /health header."""
from __future__ import annotations

import os

import pytest

from spoolwarden import datastore_mode as dm

pytestmark = pytest.mark.datastore_record   # these tests write their own record (plan 4.9 opt-out)
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.MIGRATING: {"earlier_mode": dm.LEGACY_SPLIT, "generation": 2},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2}}
FORCED = (dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED)    # the modes in which the mode decides sign-in


@pytest.fixture
def etc(tmp_path, monkeypatch):
    """A settings folder of the test's own, with Enterprise saved off."""
    d = tmp_path / "etc"
    d.mkdir()
    monkeypatch.setenv("FK_ETC", str(d))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(d))
    (d / "config.json").write_text('{"modules": {"server": true}}', encoding="utf-8")
    from spoolwarden import config
    getattr(config, "forget", lambda: None)()
    return d


@pytest.fixture
def rec(tmp_path, monkeypatch, etc):
    """Point the reader at a record in tmp_path; returns a writer: rec(mode)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode: str):
        path.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
        return path
    yield write
    dm.forget_cache()


def _lose_settings(etc):
    for name in ("config.json", "config.xml"):
        (etc / name).unlink(missing_ok=True)
    from spoolwarden import config
    getattr(config, "forget", lambda: None)()


def _install_enterprise(etc):
    (etc / "enterprise").mkdir(exist_ok=True)
    (etc / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")


# ---- the decision (plan 4.6)

@posix_only
@pytest.mark.parametrize("mode", FORCED)
def test_the_mode_forces_enterprise_sign_in_whatever_the_settings_say(rec, etc, mode):
    from spoolwarden import enterprise
    rec(mode)
    assert not enterprise.is_enabled()                         # the settings say Enterprise is off
    assert dm.enterprise_auth_forced() and enterprise.auth_enabled() and enterprise.auth_enabled(on=False)
    _lose_settings(etc)
    assert enterprise.auth_enabled()


@posix_only
def test_home_keeps_the_module_flag(rec, etc):
    from spoolwarden import enterprise
    rec(dm.HOME)
    assert not dm.enterprise_auth_forced() and not enterprise.auth_enabled()
    assert enterprise.auth_enabled(on=True)
    _lose_settings(etc)
    assert not enterprise.auth_enabled()


@posix_only
def test_legacy_split_closes_only_the_failure_cases(rec, etc):
    from spoolwarden import enterprise
    rec(dm.LEGACY_SPLIT)
    assert not enterprise.auth_enabled()                        # a readable "off" keeps today's behaviour (AT02-7b)
    _lose_settings(etc)
    assert not enterprise.auth_enabled()                        # no database.xml: Enterprise was never installed
    _install_enterprise(etc)
    assert enterprise.auth_enabled()                            # both files gone after Enterprise: the policy decides
    (etc / "config.json").write_text('{"web": {}}', encoding="utf-8")
    assert enterprise.auth_enabled()                            # the modules key lost
    (etc / "config.json").write_text("{damaged", encoding="utf-8")
    assert enterprise.auth_enabled()                            # a damaged file
    (etc / "config.json").write_text('{"modules": {"server": true}}', encoding="utf-8")
    assert not enterprise.auth_enabled()


@posix_only
def test_a_mode_change_is_seen_at_the_next_request(rec, etc):
    from spoolwarden import enterprise
    rec(dm.LEGACY_SPLIT)
    assert not enterprise.auth_enabled()
    rec(dm.ENTERPRISE_PG)
    assert enterprise.auth_enabled()


# ---- break-glass (plan 4.6, T02-D2 default)

@posix_only
@pytest.mark.parametrize("mode,allowed", [(dm.HOME, True), (dm.LEGACY_SPLIT, True), (dm.ENTERPRISE_PG, False),
                                          (dm.MIGRATING, False), (dm.RECOVERY_REQUIRED, False)])
def test_break_glass_answers_no_request_in_the_postgresql_modes(rec, monkeypatch, mode, allowed):
    from spoolwarden.enterprise.store import break_glass
    rec(mode)
    monkeypatch.setattr(break_glass, "read_state", lambda: {"login": "off", "network": "open"})
    assert break_glass.is_active() is allowed and break_glass.network_open() is allowed
    toggles = break_glass.overlay_toggles({"multiuser_login": True, "rbac": True})
    assert toggles == ({"multiuser_login": not allowed, "rbac": not allowed})


# ---- gates read per request

@posix_only
def test_api_gates_take_the_mode(rec, monkeypatch):
    from spoolwarden import enterprise
    from spoolwarden.api import middleware
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    rec(dm.HOME)
    assert middleware._auth_on() is False and middleware._pc_multiuser() is False   # module off, as today

    def down():
        raise StoreUnavailable("down")
    monkeypatch.setattr(enterprise.policy, "get_toggles", down)
    rec(dm.ENTERPRISE_PG)
    assert middleware._auth_on() is True
    with pytest.raises(StoreUnavailable):                      # the policy cannot be read: the 503 handler answers
        middleware._pc_multiuser()
    monkeypatch.setattr(enterprise.policy, "get_toggles", lambda: {"multiuser_login": True})
    assert middleware._pc_multiuser() is True                  # the settings say off; the database policy decides


@posix_only
def test_api_info_asks_for_sign_in_when_the_mode_forces_it(rec, monkeypatch):
    from spoolwarden.api import middleware
    rec(dm.HOME)
    assert middleware._enterprise_info({}, frozenset({"server"})) == {"enabled": False, "login_required": False,
                                                                      "methods": []}
    rec(dm.ENTERPRISE_PG)
    try:
        info = middleware._enterprise_info({}, frozenset({"server"}))
    except Exception:  # noqa: BLE001 - the policy is unreadable here: refused, never "Enterprise off"
        return
    assert info.get("enabled") is not False


@posix_only
def test_the_plugin_and_the_root_helper_follow_the_mode(rec, etc):
    from spoolwarden.helper import tx
    from spoolwarden.plugins.enterprise import plugin
    rec(dm.HOME)
    assert not plugin._enterprise_enabled() and not tx._enterprise_enabled()
    rec(dm.RECOVERY_REQUIRED)
    assert plugin._enterprise_enabled() and tx._enterprise_enabled()


@posix_only
def test_a_request_that_turns_enterprise_off_needs_the_fresh_proof_after_a_settings_loss(rec, etc):
    from spoolwarden.helper import _access_floors as floors
    rec(dm.HOME)
    assert floors._drops_enterprise("module", {"name": "enterprise", "on": False}) is False   # already off
    rec(dm.ENTERPRISE_PG)
    assert floors._drops_enterprise("module", {"name": "enterprise", "on": False}) is True
    assert floors._drops_enterprise("apply", {}) is True


# ---- readiness (plan 4.10)

@posix_only
@pytest.mark.parametrize("mode,state", [(dm.HOME, "ok"), (dm.LEGACY_SPLIT, "ok"), (dm.ENTERPRISE_PG, "ok"),
                                        (dm.MIGRATING, "maintenance"), (dm.RECOVERY_REQUIRED, "refused")])
def test_the_checks_row_states_the_mode_whether_or_not_enterprise_is_on(rec, monkeypatch, mode, state):
    from spoolwarden import cli, status
    rec(mode)
    rows = list(status.datastore_rows())
    assert len(rows) == 1 and rows[0].key == "hub.datastore-mode"
    assert (mode in rows[0].text) or state == "maintenance"
    assert (rows[0].state == status.OK) is (state == "ok")
    if state != "ok":
        f = dm.health_fields()
        assert f["state"] == state and f["action"] and rows[0].fix == f["action"] and f["message"] in rows[0].text
    if state == "maintenance":
        assert "maintenance" in rows[0].text
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    assert any(r.key == "hub.datastore-mode" for r in status.rows({"modules": {}}))   # no module on at all


@posix_only
def test_the_record_missing_is_a_failed_row_with_its_action(tmp_path, monkeypatch):
    from spoolwarden import status
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "nothing" / dm.RECORD_NAME)
    dm.forget_cache()
    try:
        (row,) = status.datastore_rows()
    finally:
        dm.forget_cache()
    assert row.state == status.FAIL and dm.REASONS["record_missing"] in row.text and row.fix == dm.ACTIONS["record_missing"]


def _health_client():
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.api import routes_core
    return TestClient(Starlette(routes=[Route("/api/health", routes_core.health_get)]))


@posix_only
@pytest.mark.parametrize("mode,reason", [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_row")])
def test_api_health_answers_503_with_the_reason(rec, mode, reason):
    rec(mode)
    r = _health_client().get("/api/health")
    body = r.json()
    assert r.status_code == 503 and body["code"] == dm.REFUSAL_CODE and body["reason"] == reason
    assert body["action"] and body["datastore"]["mode"] == mode and r.headers["cache-control"] == "no-store"


@posix_only
def test_api_health_carries_the_mode_when_healthy(rec, monkeypatch):
    from spoolwarden.api import routes_core
    rec(dm.LEGACY_SPLIT)
    monkeypatch.setattr(routes_core.health, "health_view", lambda **kw: {"checks": []})
    monkeypatch.setattr(routes_core, "_current_checks", lambda: [])
    r = _health_client().get("/api/health")
    assert r.status_code == 200 and r.json()["datastore"] == {"mode": dm.LEGACY_SPLIT, "state": "ok", "generation": "1"}


@posix_only
@pytest.mark.parametrize("mode,state", [(dm.HOME, "ok"), (dm.MIGRATING, "maintenance")])
def test_web_health_keeps_the_body_ok_and_carries_the_mode_in_headers(rec, mode, state):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.web import app as web_app
    rec(mode)
    r = TestClient(Starlette(routes=[Route("/health", web_app.health)])).get("/health")
    assert r.status_code == 200 and r.text == "ok" and r.headers["x-spoolwarden-datastore-mode"] == mode
    assert r.headers["x-spoolwarden-datastore-state"] == state
    assert ("x-spoolwarden-datastore-reason" in r.headers) is (state != "ok")


# ---- per-request policy failures through the mounted handlers (review 251)


@posix_only
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_pending_login_refusal_precedes_passphrase_and_lockout(rec, tmp_path, monkeypatch, method):
    import html
    import time

    pytest.importorskip("mcp")
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.web import auth

    rec(dm.MIGRATING)
    store = auth.Store(tmp_path / "oauth.json")
    store.pending["r1"] = {"t": time.time(), "client_name": "Connector", "client_id": "cid"}
    lockout = auth.Lockout()

    def refused():
        raise dm.DatastoreRefused("migrating", mode=dm.MIGRATING)

    monkeypatch.setattr(auth, "check_passphrase", lambda *a: pytest.fail("checked passphrase during migration"))
    origin = "https://kit.example"
    routes = auth.login_routes(store, origin, tmp_path / "unused", lockout=lockout, admin_required=refused)
    client = TestClient(Starlette(routes=routes), client=("127.0.0.1", 50000))
    if method == "GET":
        reply = client.get("/login?req=r1")
    else:
        reply = client.post("/login", headers={"Origin": origin}, data={"req": "r1", "passphrase": "unused"})
    assert reply.status_code == 503
    text = html.unescape(reply.text)
    assert dm.REASONS["migrating"] in text and dm.ACTIONS["migrating"] in text
    assert "<form" not in text and not lockout.fails
    assert "r1" in store.pending and store._data is None
    assert not (tmp_path / "oauth.xml").exists()


@posix_only
def test_mounted_health_preserves_pairing_and_missing_record_action(rec, etc, monkeypatch):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden import pairing
    from spoolwarden.api import router, routes_core

    assert not dm.record_path().exists() and not (etc / "enterprise" / "database.xml").exists()
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None: ("phone", None) if token == "paired" else None)
    client = TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES)))
    assert client.get("/api/health").status_code == 401
    reply = client.get("/api/health", headers={"Authorization": "Bearer paired"})
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    body = reply.json()
    assert body["code"] == dm.REFUSAL_CODE and body["reason"] == "record_missing"
    assert body["action"] == dm.ACTIONS["record_missing"] and body["datastore"] == dm.health_fields()


@posix_only
@pytest.mark.parametrize("reader", ["problem", "filesystems"])
def test_sealed_alerts_fail_one_check_and_keep_later_rows(rec, monkeypatch, reader):
    from spoolwarden import alerts, status

    rec(dm.HOME)

    def refused():
        raise dm.DatastoreRefused("sealed_source", mode=dm.HOME)

    monkeypatch.setattr(alerts, "problem", lambda: None)
    monkeypatch.setattr(alerts, reader, refused)
    monkeypatch.setattr(status, "low_spools", lambda cfg: 1)
    failed, following = status.alerts_rows({})
    assert failed.key == "hub.alerts-settings" and failed.state == status.FAIL
    assert dm.REASONS["sealed_source"] in failed.text and failed.fix == dm.ACTIONS["sealed_source"]
    assert following.key == "hub.running-low"


@posix_only
@pytest.mark.parametrize("enterprise_route", [False, True])
@pytest.mark.parametrize("case", ["migrating", "damaged", "loopback"])
def test_setup_guards_report_migration_and_damaged_settings(rec, etc, monkeypatch, enterprise_route, case):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden import config
    from spoolwarden.enterprise.store import break_glass
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
    from spoolwarden.setup_page import SetupPage, proxy

    rec(dm.MIGRATING if case == "migrating" else dm.ENTERPRISE_PG)
    monkeypatch.setattr(break_glass, "read_state", lambda: {"login": "off", "network": "open"})
    page = SetupPage(hosts=lambda: {"kit.local"})
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0, "gen": -1, "glass": False, "nets": None, "last": None})

    def policy(**kwargs):
        # The database can enter migration while the policy is being read.
        raise dm.DatastoreRefused("migrating", mode=dm.MIGRATING)

    monkeypatch.setattr(proxy.policy, "load_policy", policy)

    async def protected(*args):
        pytest.fail("setup guard admitted a request without policy")

    route = EnterpriseRouteCtx(page).guard_auth(protected) if enterprise_route else page.guard(protected)
    path = "/setup/api/enterprise/session" if enterprise_route else "/setup/api/state"
    client = TestClient(Starlette(routes=[Route(path, route)]), base_url="https://kit.local",
                        client=("127.0.0.1" if case == "loopback" else "192.0.2.20", 50000))
    if case == "damaged":
        (etc / "config.xml").write_text("<damaged", encoding="utf-8")
        (etc / "config.json").write_text("{damaged", encoding="utf-8")
        with pytest.raises(ValueError):
            config.load()
    reply = client.get(path)
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    body = reply.json()
    reason = "recovery_required" if case == "damaged" else "migrating"
    assert body["code"] == dm.REFUSAL_CODE and body["reason"] == reason
    assert body["message"] == dm.REASONS[reason]
    if case != "damaged":
        assert body["action"] == dm.ACTIONS[reason]
    else:
        assert "modules apply" in body["action"]


@posix_only
@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "192.0.2.20"])
def test_setup_recovery_requires_a_root_terminal_even_from_loopback(rec, monkeypatch, peer):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.enterprise.store import break_glass
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.setup_page import SetupPage, proxy

    rec(dm.ENTERPRISE_PG)
    monkeypatch.setattr(break_glass, "read_state", lambda: {"login": "off", "network": "open"})
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0, "gen": -1, "glass": False, "nets": None, "last": None})

    def offline(**kwargs):
        raise StoreUnavailable("offline")

    monkeypatch.setattr(proxy.policy, "load_policy", offline)
    page = SetupPage(hosts=lambda: {"kit.local"})
    client = TestClient(Starlette(routes=page.routes()), base_url="https://kit.local", client=(peer, 50000))
    for path in ("/setup", "/setup/api/state"):
        reply = client.get(path, headers={"X-Forwarded-For": "127.0.0.1"})
        assert reply.status_code == 503
        assert "root terminal" in reply.text and "sudo spoolwarden datastore verify" in reply.text
    rec(dm.MIGRATING)
    reply = client.get("/setup")
    assert reply.status_code == 503
    assert dm.REASONS["migrating"] in reply.text and dm.ACTIONS["migrating"] in reply.text
    assert "root terminal" in reply.text and "sudo spoolwarden datastore verify" in reply.text


@posix_only
def test_mounted_display_and_assets_refuse_when_migration_starts(rec, tmp_path, monkeypatch):
    import html
    from types import SimpleNamespace

    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden import languages
    from spoolwarden.setup_page import app, manifest, proxy

    rec(dm.HOME)
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0, "gen": -1, "glass": False, "nets": None, "last": None})
    (tmp_path / "tab.js").write_text("export const marker = 1", encoding="utf-8")
    plugins = {"example": SimpleNamespace(trusted=True, static_dir=tmp_path)}
    monkeypatch.setattr(app, "plugin_static_routes", lambda page: manifest.plugin_static_routes(page, plugins=plugins))
    page = app.SetupPage(hosts=lambda: {"kit.local"})
    client = TestClient(Starlette(routes=page.routes()), base_url="https://kit.local", client=("127.0.0.1", 50000))
    asset = "/setup/plugins/example/tab.js"
    strings = "/setup/api/strings/de.js"
    assert client.get(asset).status_code == 200

    def refuse_language(code):
        raise dm.DatastoreRefused("sealed_source", "private path", mode=dm.HOME)

    monkeypatch.setattr(languages, "strings_js", refuse_language)
    reply = client.get(strings)
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["reason"] == "sealed_source" and reply.json()["action"] == dm.ACTIONS["sealed_source"]
    assert "private path" not in reply.text

    rec(dm.MIGRATING)
    for method, path in (("GET", "/setup/display"), ("GET", "/setup/api/display/status"),
                         ("POST", "/setup/api/display/status"), ("GET", asset), ("GET", strings)):
        reply = client.request(method, path)
        assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store", (method, path)
        text = html.unescape(reply.text)
        assert dm.REASONS["migrating"] in text and dm.ACTIONS["migrating"] in text
        if path.startswith("/setup/display") or path == "/setup/api/display/status":
            assert "sudo spoolwarden datastore verify" in text
        if path != "/setup/display":
            assert reply.json()["code"] == dm.REFUSAL_CODE and reply.json()["reason"] == "migrating"


def test_approval_preserves_the_hub_refusal_and_its_action():
    import io
    import json
    from urllib.error import HTTPError

    from spoolwarden.web.app import _approval_error_key

    fields = dm.refusal_fields(dm.DatastoreRefused("migrating", mode=dm.MIGRATING))
    body = json.dumps({"error": dm.REFUSAL_CODE, **fields}).encode()
    with pytest.raises(dm.DatastoreRefused) as exc:
        _approval_error_key(HTTPError("/api/auth/login", 503, "paused", {}, io.BytesIO(body)))
    assert exc.value.reason == "migrating" and exc.value.action == fields["action"]
    unavailable = HTTPError("/api/auth/login", 503, "offline", {}, io.BytesIO(b"{}"))
    assert _approval_error_key(unavailable) == "ent_db_unavailable_banner"


@pytest.mark.parametrize("code", [dm.REFUSAL_CODE, "ent_db_unavailable"])
def test_approver_outage_releases_the_login_attempt(tmp_path, monkeypatch, code):
    import html
    import io
    import json
    import time
    from functools import partial
    from types import SimpleNamespace
    from urllib.error import HTTPError

    pytest.importorskip("mcp")
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.web import app, auth

    store = auth.Store(tmp_path / "oauth.json")
    store.pending["r1"] = {"t": time.time(), "client_name": "Connector", "client_id": "cid"}
    lockout = auth.Lockout()
    origin = "https://kit.example"
    kit = SimpleNamespace(base=origin, _token=lambda: "web", _ctx=lambda: None)
    calls = []

    def hub(req, timeout, ctx):
        calls.append(req.selector)
        if req.selector == "/api/auth/approver":
            body = {"error": code}
            if code == dm.REFUSAL_CODE:
                body.update(dm.refusal_fields(dm.DatastoreRefused("migrating", mode=dm.MIGRATING)))
            raise HTTPError(req.full_url, 503, "paused", {}, io.BytesIO(json.dumps(body).encode()))
        return {"/api/auth/login": {"token": "session"}, "/api/auth/me": {"user": {"id": "admin"}},
                "/api/auth/logout": {}}[req.selector]

    monkeypatch.setattr(app.slots, "_http_json", hub)
    monkeypatch.setattr(app, "_approval_session_status", lambda token: (True, False, "admin"))
    monkeypatch.setattr(auth, "check_passphrase", lambda *a: True)
    routes = auth.login_routes(store, origin, tmp_path / "unused", lockout=lockout, admin_required=lambda: True,
                               admin_check=partial(app.hub_admin_approval, lambda: kit))
    client = TestClient(Starlette(routes=routes), client=("127.0.0.1", 50000))
    reply = client.post("/login", headers={"Origin": origin}, data={
        "req": "r1", "passphrase": "unused", "admin_username": "admin", "admin_password": "test"})
    assert calls == ["/api/auth/login", "/api/auth/me", "/api/auth/approver", "/api/auth/logout"]
    assert reply.status_code == 503 and not lockout.fails
    assert "r1" in store.pending and store._data is None
    assert not (tmp_path / "oauth.xml").exists()
    if code == dm.REFUSAL_CODE:
        text = html.unescape(reply.text)
        assert dm.REASONS["migrating"] in text and dm.ACTIONS["migrating"] in text


@posix_only
def test_helper_mode_refusal_survives_setup_and_hub_signin(rec, monkeypatch):
    import json
    from starlette.requests import Request
    from spoolwarden.api import routes_enterprise
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
    from spoolwarden.setup_page import SetupPage, auth_gate

    rec(dm.MIGRATING)
    fields = dm.refusal_fields(dm.DatastoreRefused("migrating", mode=dm.MIGRATING))
    monkeypatch.setattr(helper_client, "_TRANSPORT", lambda req: {
        "ok": False, "status": 503, "error": "paused", **fields})
    with pytest.raises(helper_client.HelperRefused) as exc:
        helper_client.call("enterprise_signin")
    outcome = helper_client.map_refusal_to_outcome(exc.value)
    ctx = EnterpriseRouteCtx(SetupPage(hosts=lambda: {"kit.local"}))
    request = Request({"type": "http", "headers": []})
    setup = [auth_gate._store_error_json(exc.value), ctx.format_hub_outcome(request, outcome)]
    api = routes_enterprise._format_refused_outcome(outcome, exchange_shape=False, legacy_mfa=False)
    for reply in [*setup, api]:
        assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
        body = json.loads(reply.body)
        for key in ("code", "reason", "mode", "action"):
            assert body[key] == fields[key]
        if reply in setup:
            assert b"sudo spoolwarden datastore verify" in reply.body


@posix_only
def test_hub_approver_preserves_helper_refusal(rec, monkeypatch):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.api import routes_enterprise
    from spoolwarden.enterprise.auth import helper_client

    rec(dm.MIGRATING)
    fields = dm.refusal_fields(dm.DatastoreRefused("migrating", mode=dm.MIGRATING))
    monkeypatch.setattr(helper_client, "_TRANSPORT", lambda req: {
        "ok": False, "status": 503, "error": "paused", **fields})
    monkeypatch.setattr(routes_enterprise, "_device_kind", lambda *a: "web")
    monkeypatch.setattr(routes_enterprise, "_auth_on", lambda request: True)

    async def approved_device(request):
        request.state.device = "web"
        return await routes_enterprise.auth_approver(request)

    path = "/api/auth/approver"
    client = TestClient(Starlette(routes=[Route(path, approved_device, methods=["POST"])]))
    reply = client.post(path, json={"user_id": "admin", "approved_at": 1, "token": "session"})
    assert reply.status_code == 503 and reply.json()["error"] == dm.REFUSAL_CODE
    for key in ("reason", "mode", "action"):
        assert reply.json()[key] == fields[key]


def _damage_settings(etc):
    from spoolwarden import config

    (etc / "config.xml").write_text("<damaged", encoding="utf-8")
    (etc / "config.json").write_text("{damaged", encoding="utf-8")
    with pytest.raises(ValueError):
        config.load()


@posix_only
def test_settings_damaged_after_start_do_not_open_intake_or_bypass_the_hub(rec, etc):
    from types import SimpleNamespace

    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.api import routes_core
    from spoolwarden.web.intake.app import IntakeApp
    from spoolwarden.web.mcp_tools import Tools

    rec(dm.ENTERPRISE_PG)
    tools = Tools(None, kit_writes=True)
    app = IntakeApp(tools, public_url=None, lan_cidrs=["127.0.0.0/8"])
    client = TestClient(Starlette(routes=app.routes()), client=("127.0.0.1", 50000))
    _damage_settings(etc)
    assert tools._through_hub()
    for path in ("/intake", "/intake/api/tag", "/intake/manifest.webmanifest",
                 "/intake/manifest-light.webmanifest", "/intake/manifest-dark.webmanifest"):
        reply = client.get(path)
        assert reply.status_code == 503 and "modules apply" in reply.text
    assert reply.json()["reason"] == "recovery_required"
    with pytest.raises(dm.DatastoreRefused) as exc:
        routes_core.info_body(SimpleNamespace(on=frozenset({"server"})))
    assert exc.value.reason == "recovery_required"


@posix_only
def test_proxy_cache_rechecks_the_mode_before_its_ttl_expires(rec, monkeypatch):
    from spoolwarden.setup_page import proxy

    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0, "gen": -1, "glass": False, "nets": None, "last": None})
    monkeypatch.setattr(proxy.policy, "network_generation", lambda: 42)
    monkeypatch.setattr(proxy, "_break_glass_active_now", lambda *a: False)
    calls = []

    def read():
        calls.append(dm.read_mode().mode)
        return (), (None, False)

    monkeypatch.setattr(proxy, "_read_network_state", read)
    rec(dm.HOME)
    proxy.trusted_proxy_nets()
    proxy.trusted_proxy_nets()
    rec(dm.ENTERPRISE_PG)
    proxy.trusted_proxy_nets()
    assert calls == [dm.HOME, dm.ENTERPRISE_PG]


@posix_only
def test_display_reports_postgresql_outage_without_a_network_exception(rec, monkeypatch):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.setup_console import kiosk
    from spoolwarden.setup_page import SetupPage

    rec(dm.ENTERPRISE_PG)
    page = SetupPage(hosts=lambda: {"kit.local"})

    def offline(*args):
        raise StoreUnavailable("offline")

    monkeypatch.setattr(SetupPage, "_lan", offline)
    client = TestClient(Starlette(routes=kiosk.display_routes(page)), base_url="https://kit.local")
    for path in ("/setup/display", "/setup/api/display/status"):
        reply = client.get(path)
        assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
        assert "root terminal" in reply.text and "sudo spoolwarden datastore verify" in reply.text
    assert reply.json()["code"] == "ent_db_unavailable"


@posix_only
@pytest.mark.parametrize("enterprise_route", [False, True])
@pytest.mark.parametrize("code", [dm.REFUSAL_CODE, "ent_db_unavailable"])
def test_setup_helper_refusal_includes_the_root_command(rec, monkeypatch, enterprise_route, code):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
    from spoolwarden.setup_page import Refused, SetupPage, proxy

    rec(dm.ENTERPRISE_PG)
    page = SetupPage(hosts=lambda: {"kit.local"})
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0, "gen": -1, "glass": False, "nets": None, "last": None})
    monkeypatch.setattr(proxy, "_read_network_state", lambda: ((), (None, False)))
    monkeypatch.setattr(SetupPage, "_lan", lambda *args: True)

    async def authorized(*args, **kwargs):
        return {}, None, None

    async def offline(*args):
        if code == dm.REFUSAL_CODE:
            raise Refused(503, "paused", code=code, reason="migrating", action=dm.ACTIONS["migrating"])
        raise Refused(503, "offline", code=code)

    monkeypatch.setattr(SetupPage, "_authorize_request", authorized)
    route = EnterpriseRouteCtx(page).guard_auth(offline) if enterprise_route else page.guard(offline)
    client = TestClient(Starlette(routes=[Route("/setup/test", route)]), base_url="https://kit.local",
                        client=("127.0.0.1", 50000))
    reply = client.get("/setup/test")
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["code"] == code and "sudo spoolwarden datastore verify" in reply.text
    if code == dm.REFUSAL_CODE:
        assert reply.json()["action"] == dm.ACTIONS["migrating"]


@posix_only
@pytest.mark.parametrize("gate", ["_admin_allowlist_denied_global", "_rbac_denied"])
def test_health_preserves_the_reason_if_a_late_device_gate_fails(rec, monkeypatch, gate):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden import enterprise, pairing
    from spoolwarden.api import middleware, router, routes_core
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    rec(dm.MIGRATING)
    calls = []

    def offline(*args):
        calls.append(gate)
        raise StoreUnavailable("offline")

    monkeypatch.setattr(pairing, "authorize", lambda *a, **kw: ("phone", None))
    monkeypatch.setattr(middleware, "_legacy_device_tokens_disabled", lambda *a: False)
    monkeypatch.setattr(middleware, "_device_caller", lambda *a: ({"role": "test", "kind": "test"}, None))
    monkeypatch.setattr(enterprise.rbac, "is_admin_role", lambda role: gate == "_admin_allowlist_denied_global")
    monkeypatch.setattr(middleware, gate, offline)
    client = TestClient(Starlette(routes=router.mount_routes(routes_core.ROUTES)))
    reply = client.get("/api/health", headers={"Authorization": "Bearer paired"})
    assert calls == [gate] and reply.status_code == 503
    assert reply.json()["datastore"] == dm.health_fields() and reply.json()["reason"] == "migrating"


@posix_only
@pytest.mark.parametrize("scim", [True, False])
def test_damaged_settings_at_the_inner_setup_gate_refuse_with_recovery(rec, etc, monkeypatch, scim):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden import setup_page
    from spoolwarden.setup_console import trust_tab
    from spoolwarden.setup_console.enterprise import routes_users
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
    from spoolwarden.setup_page import SetupPage, app

    rec(dm.ENTERPRISE_PG)
    page = SetupPage(hosts=lambda: {"kit.local"})
    monkeypatch.setattr(SetupPage, "_lan", lambda *args: True)
    monkeypatch.setattr(SetupPage, "_client_key", lambda *args: "local")
    monkeypatch.setattr(setup_page, "trusted_proxy_nets", lambda: ())
    monkeypatch.setattr(app, "trusted_proxy_nets", lambda: ())

    async def authorized(*args, **kwargs):
        return {}, None, None

    async def scim_gate(request):
        return await routes_users._scim_gate(EnterpriseRouteCtx(page), request)

    monkeypatch.setattr(SetupPage, "_authorize_request", authorized)
    route = scim_gate if scim else trust_tab.routes(page)[0][1]
    client = TestClient(Starlette(routes=[Route("/setup/test", route)]), base_url="https://kit.local")
    _damage_settings(etc)
    reply = client.get("/setup/test")
    assert reply.status_code == 503 and reply.json()["reason"] == "recovery_required"
    assert "modules apply" in reply.json()["action"]
