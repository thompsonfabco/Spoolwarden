"""GET /api/security: the built rows of the Security table with the value the Hub uses, read-only and without secrets."""
from __future__ import annotations

import json

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import config, pairing, reader_tokens, security_view, web_access
from spoolwarden.api import create_app, middleware, routes_security
from spoolwarden.enterprise import auth_enabled, rbac
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import break_glass
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web import mcp_tools
from spoolwarden.web.intake import IntakeApp
from spoolwarden.web.slots import INTAKE_DEVICE

MODULES = {"web": True, "remote": True, "updates": True}  # the features of the test Hub
PASSPHRASE = "orange-otter-lantern"  # must never appear in an answer
TRUSTED_NAME = "Office PC"  # a trusted computer's name, must never appear in an answer
BUILT = ["require_code", "code_tries", "trusted", "trusted_days", "lan", "hosts", "private_only", "mdns", "device_idle_days",
         "public_changes",
         "passphrase", "passphrase_required", "login_tries", "connector_days", "push", "auto_updates", "update_schedule"]  # rows built


@pytest.fixture(autouse=True)
def hub(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"modules": dict(MODULES)})
    helper_client.set_transport(lambda req: {"ok": True, "enabled": True, "trusted": True, "id": "a1", "name": TRUSTED_NAME})
    yield tmp_path
    helper_client.set_transport(None)


def _save(modules=MODULES, **settings):
    config.save({"modules": dict(modules), **settings})


def _set_values(tmp_path):
    _save(web={"lan": ["192.168.77.0/24"], "printer_changes": True, "push": True},
          setup={"hosts": ["myhub.lan", "other.lan", "third.lan"]}, updates={"schedule": "weekly"})
    (tmp_path / "etc" / "web_passphrase").write_text(PASSPHRASE, encoding="utf-8")


def _rows() -> dict:
    return {r["id"]: r for r in security_view.rows()}


def _values() -> dict:
    return {i: r.get("value", r["state"]) for i, r in _rows().items()}


def _enterprise(monkeypatch, *toggles):
    """Enterprise sign-in rules apply, with these policy toggles on."""
    monkeypatch.setattr("spoolwarden.enterprise.auth_enabled", lambda *a, **k: True)
    monkeypatch.setattr("spoolwarden.enterprise.policy.get_toggles",
                        lambda: break_glass.overlay_toggles({k: True for k in toggles}))


def test_every_built_row_carries_the_value_the_hub_uses(hub):
    _set_values(hub)
    assert list(_rows()) == BUILT
    assert _values() == {"require_code": True, "code_tries": 5, "trusted": True, "trusted_days": 90, "lan": {"count": 1},
                         "hosts": {"count": 3}, "private_only": True, "mdns": True, "device_idle_days": 0,
                         "public_changes": True,
                         "passphrase": {"set": True}, "passphrase_required": True, "login_tries": 5, "connector_days": 60,
                         "push": True, "auto_updates": True, "update_schedule": "weekly"}
    assert {r["state"] for r in _rows().values()} == {"ok"}
    assert _rows()["lan"] == {"id": "lan", "group": "reach", "kind": "list", "label": "settings_security_lan_label",
                              "explain": "settings_security_lan_explain", "state": "ok", "value": {"count": 1}}


def test_an_absent_key_shows_the_default():
    values = _values()
    assert values["lan"] == {"count": len(config.DEFAULTS["web"]["lan"])} and values["hosts"] == {"count": 0}
    assert values["public_changes"] is False and values["push"] is False and values["update_schedule"] == "daily"
    assert values["passphrase"] == {"set": False}


def test_rows_of_a_module_that_is_off_are_left_out():
    _save(modules={"remote": True})
    at_home = ["require_code", "code_tries", "trusted", "trusted_days", "lan", "hosts", "private_only", "mdns", "device_idle_days"]
    assert list(_rows()) == [*at_home, "passphrase", "auto_updates"]
    assert _rows()["auto_updates"]["value"] is False
    _save(modules={})
    assert list(_rows()) == [*at_home, "auto_updates"]


def test_a_value_the_hub_cannot_use_is_unknown_and_never_a_default(monkeypatch):
    _save(web={"push": "yes", "printer_changes": 1}, setup={"hosts": "a.lan"}, updates={"schedule": "hourly"})
    values = _values()
    assert [values[i] for i in ("push", "public_changes", "hosts", "update_schedule")] == ["unknown"] * 4
    assert "value" not in _rows()["push"]
    helper_client.set_transport(lambda req: {"ok": False, "status": 503, "error": "away"})
    assert _values()["trusted"] == "unknown"

    def denied():
        raise PermissionError("no")

    monkeypatch.setattr(security_view, "_passphrase_set", denied)
    assert _values()["passphrase"] == "unknown"


def test_unreadable_settings_leave_every_setting_unknown(monkeypatch):
    def broken(load):
        raise OSError("unreadable")

    monkeypatch.setattr(security_view.datastore_mode, "read_settings", broken)
    values = _values()
    assert [values[i] for i in ("lan", "hosts", "public_changes", "push", "update_schedule")] == ["unknown"] * 5


def test_a_row_built_later_comes_through(monkeypatch):
    later = {"id": "made_up", "key": "security.made_up", "kind": "int", "default": "0", "off": "0",  # no such setting
             "group": "devices", "label": "l", "explain": "e", "where": "hub"}
    built = (*security_view.table(), later)
    monkeypatch.setattr(security_view, "table", lambda: built)
    rows = _rows()
    assert rows["made_up"]["value"] == 0 and rows["made_up"]["off"] == 0


def test_the_answer_holds_no_address_name_or_passphrase(hub):
    _set_values(hub)
    body = json.dumps(security_view.answer())
    for secret in ("192.168.77", "myhub.lan", "other.lan", PASSPHRASE, TRUSTED_NAME, "a1\""):
        assert secret not in body, secret
    assert security_view.answer()["console_path"] == "#settings/security"


def _auth(name="Phone", role=None, scope=None):
    return {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue(name, role=role, scope=scope).code)}


def test_only_a_paired_device_and_the_web_unit_may_read_it(fake_inventory):
    app = create_app(sm=InventoryClient(fake_inventory))
    reader = {"Authorization": "Bearer " + reader_tokens.TokenStore().issue("bench")[1]}
    allowed = (_auth(), _auth(INTAKE_DEVICE, role=web_access.WEB_ROLE))
    refused = (_auth("Viewer", role=pairing.VIEWER_ROLE), _auth("HA", role=pairing.HA_CONTROL_ROLE),
               _auth("station", scope="station"), reader, {})
    with TestClient(app) as c:
        for headers in allowed:
            r = c.get("/api/security", headers=headers)
            assert r.status_code == 200 and [x["id"] for x in r.json()["rows"]] == BUILT
        for headers in refused:
            assert c.get("/api/security", headers=headers).status_code in (401, 403), headers
    assert ("GET", "/api/security") in middleware.WEB_ROUTES
    assert ("GET", "/api/security") not in middleware.HA_CONTROL_ROUTES


def test_with_roles_on_the_system_settings_right_is_needed():
    for path in ("/api/security", "/intake/api/security"):
        assert rbac.route_permission("GET", path) == ("system.settings", rbac.RO)
    assert middleware._rbac_denied({"type": "user", "role": "viewer"}, "GET", "/api/security") == "system.settings"
    assert middleware._rbac_denied({"type": "user", "role": "operator"}, "GET", "/api/security") is None
    assert IntakeApp._rbac_denied({"role": "viewer"}, "GET", "/intake/api/security") is True


def test_with_roles_on_a_paired_phone_without_the_settings_right_is_refused(fake_inventory, monkeypatch):
    app = create_app(sm=InventoryClient(fake_inventory))
    phone, web_unit = _auth(), _auth(INTAKE_DEVICE, role=web_access.WEB_ROLE)
    _enterprise(monkeypatch, "rbac")
    with TestClient(app) as c:
        r = c.get("/api/security", headers=phone)
        assert r.status_code == 403 and "system.settings required" in r.text
        assert c.get("/api/security", headers=web_unit).status_code == 200


class _Kit:
    def __init__(self):
        self.calls = []

    def get(self, path, **kw):
        self.calls.append(path)
        return security_view.answer()


def test_the_web_app_gets_it_at_home_and_not_at_the_public_address(fake_inventory):
    sm, kit = InventoryClient(fake_inventory), _Kit()
    sm.ensure_fields()

    def client(public_url, base):
        tools = mcp_tools.Tools(sm, kit_api=kit, kit_writes=True)
        app = IntakeApp(tools, public_url=public_url, lan_cidrs=["192.168.1.0/24"], push=False,
                        host_ok=lambda r: True, kit_api=kit)
        return TestClient(Starlette(routes=app.routes()), base_url=base, client=("192.168.1.50", 1234))

    with client(None, "https://hub.local:8710") as c:
        assert c.get("/intake/api/security").json()["console_path"] == "#settings/security"
    assert kit.calls == ["/api/security"]
    with client("https://hub.example", "https://hub.example") as c:
        r = c.get("/intake/api/security")
        assert r.status_code == 403 and r.json()["error"] == "home_only"
    assert kit.calls == ["/api/security"]


def _handler() -> TestClient:
    """The route's handler alone: who may call it is checked above."""
    return TestClient(Starlette(routes=[Route("/api/security", routes_security.security_get)]))


def test_sign_in_governs_the_trusted_switch_until_break_glass(monkeypatch):
    assert not auth_enabled(on=False)
    _enterprise(monkeypatch, "multiuser_login")
    trusted = _rows()["trusted"]
    assert trusted["state"] == "governed" and trusted["governed_by"] == "enterprise" and "value" not in trusted
    governed = ("trusted", "trusted_days")
    assert {i: r["state"] for i, r in _rows().items() if i not in governed} == dict.fromkeys([i for i in BUILT if i not in governed], "ok")
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    assert _rows()["trusted"]["state"] == "ok"


def test_a_store_that_does_not_answer_leaves_governed_rows_unknown(monkeypatch):
    _enterprise(monkeypatch)

    def away():
        raise StoreUnavailable()

    monkeypatch.setattr("spoolwarden.enterprise.policy.get_toggles", away)
    r = _handler().get("/api/security")
    rows = {x["id"]: x for x in r.json()["rows"]}
    assert r.status_code == 200 and rows["trusted"]["state"] == "unknown" and rows["lan"]["state"] == "ok"


def test_a_helper_that_is_away_still_answers():
    def away(req):
        raise OSError("no socket")

    helper_client.set_transport(away)
    r = _handler().get("/api/security")
    trusted = {x["id"]: x for x in r.json()["rows"]}["trusted"]
    assert r.status_code == 200 and trusted["state"] == "unknown"
