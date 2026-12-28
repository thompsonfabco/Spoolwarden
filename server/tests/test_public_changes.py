"""One option "changes from the public address" for printers, alerts and voice (`web.public_changes`), beside the older
`web.printer_changes`: the four states of the two flags, the database, updates and a put-back older release."""
from __future__ import annotations

import io
import sys

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import cli, config, modules, pairing, security_limits, security_view
from spoolwarden.api import create_app
from spoolwarden.cli import config_items, config_menu
from spoolwarden.helper import ops_storage
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.web import mcp_tools
from spoolwarden.web.intake import IntakeApp
from spoolwarden.web.printers_app import PrintersApp
from spoolwarden.web.slots import INTAKE_DEVICE

PUBLIC_ORIGIN = "https://hub.example"       # the web app's public address
HOME_ORIGIN = "https://hub.local:8710"      # the Hub's own page at home
CLIENT = ("192.168.1.50", 1234)             # a computer on the home network
STATES = {                                  # (printer_changes, public_changes) stored -> what the public address may change
    (None, None): "off", (False, False): "off", (True, None): "printers", (True, False): "printers",
    (False, True): "off", (True, True): "on",
}
WRITES = (("PATCH", "voice", {"volume": 75}), ("POST", "voice/test", {}), ("PATCH", "alerts", {}))  # the home-only writes


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    pairing.make_cert("hubhost", [], tmp_path / "etc")
    return tmp_path


@pytest.fixture
def quiet(monkeypatch):
    """The helper's writes without its event and its service restarts."""
    for name in ("_emit_settings_changed", "_restart_web", "_restart_kit"):
        monkeypatch.setattr(ops_storage, name, lambda *a, **k: None)


def put(printer, public) -> None:
    cfg = config.load()
    web = dict(cfg.get("web") or {})
    for key, value in (("printer_changes", printer), ("public_changes", public)):
        web.pop(key, None)
        if value is not None:
            web[key] = value
    config.save({**cfg, "web": web})


def flags() -> tuple:
    web = config.load()["web"]
    return web.get("printer_changes"), web.get("public_changes")


class Recorder:
    """Records what reached the Hub."""

    def __init__(self):
        self.calls = []  # (method, path) of every call

    def _call(self, method, path):
        self.calls.append((method, path))
        return {}

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, body):
        return self._call("POST", path)

    def patch(self, path, body):
        return self._call("PATCH", path)


def intake(hub, public_url):
    tools = mcp_tools.Tools(InventoryClient("http://127.0.0.1:9"), kit_api=hub, kit_writes=True)
    return IntakeApp(tools, public_url=public_url, lan_cidrs=["192.168.1.0/24"], push=False, host_ok=lambda r: True,
                     kit_api=hub)


@pytest.mark.parametrize("stored,state", list(STATES.items()))
def test_the_web_app_at_both_addresses(stored, state):
    put(*stored)
    assert security_limits.public_state(config.load()) == state
    for origin, public_url in ((PUBLIC_ORIGIN, PUBLIC_ORIGIN + "/filament"), (HOME_ORIGIN, None)):
        hub, public = Recorder(), public_url is not None
        app = intake(hub, public_url)
        assert PrintersApp(app, hub).changes_allowed() is (not public or stored[0] is True)
        with TestClient(Starlette(routes=app.routes()), base_url=origin, client=CLIENT) as c:
            for path in ("voice", "alerts"):
                assert c.get(f"/intake/api/{path}").json().get("public_changes") == (state if public else None)
            hub.calls.clear()
            for method, path, body in WRITES:
                r = c.request(method, f"/intake/api/{path}", json=body, headers={"origin": origin})
                assert r.status_code == (403 if public and state != "on" else 200), (path, r.text)
        assert len(hub.calls) == (0 if public and state != "on" else len(WRITES))


def _token(name, role=None) -> dict:
    return {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue(name, role=role).code)}


def _refused(c, headers, method, path, body) -> bool:
    r = c.request(method, f"/api/{path}", headers=headers, json=body)
    return r.status_code == 403


@pytest.mark.parametrize("stored,state", list(STATES.items()))
def test_the_hub_lets_each_caller_through_by_the_flags(stored, state):
    """The web unit's token (the public address), the Hub's home page token, and one without the right."""
    put(*stored)
    c = TestClient(create_app(sm=InventoryClient("http://127.0.0.1:9")), raise_server_exceptions=False)
    web, home = _token("web (MCP)", pairing.WEB_ROLE), _token(INTAKE_DEVICE, pairing.WEB_ROLE)
    viewer = _token("viewer", pairing.VIEWER_ROLE)
    printer = ("POST", "printers/test", {})
    for method, path, body in WRITES:
        assert _refused(c, web, method, path, body) is (state != "on"), path
        assert not _refused(c, home, method, path, body), path
        assert _refused(c, viewer, method, path, body), path
    assert _refused(c, web, *printer) is (stored[0] is not True)
    assert not _refused(c, home, *printer)
    assert _refused(c, viewer, *printer)


@pytest.mark.parametrize("stored,state", list(STATES.items()))
def test_the_security_row_says_printers_only(stored, state):
    put(*stored)
    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "web": True, "server": True}
    config.save(cfg)
    row = {r["id"]: r for r in security_view.rows()}["public_changes"]
    assert row["value"] is (state == "on")
    assert row.get("printers_only", False) is (state == "printers")


@pytest.mark.parametrize("old,state", [(True, "printers"), (False, "off")])
def test_an_update_from_the_old_flag(old, state):
    put(old, None)
    assert security_limits.public_state(config.load()) == state


def test_the_new_option_writes_both_and_an_older_release_is_understood(quiet):
    ops_storage._general({"key": "web.public_changes", "value": True})
    assert flags() == (True, True)
    ops_storage._general_group({"values": {"web.public_changes": False}})
    assert flags() == (False, False)
    put(True, False)                    # an older release's file: it knows and writes its own flag only
    assert security_limits.public_state(config.load()) == "printers"
    ops_storage._general({"key": "web.public_changes", "value": True})
    put(False, True)                    # "off" said in the older release holds after the update
    assert security_limits.public_state(config.load()) == "off"
    ops_storage._general({"key": "web.printer_changes", "value": True})
    assert flags() == (True, False)     # the old name is printers only


def test_one_save_with_both_names_is_refused(quiet):
    for old, new in ((False, True), (True, False)):
        put(True, False)
        with pytest.raises(ops_storage.Refused):
            ops_storage._general_group({"values": {"web.printer_changes": old, "web.public_changes": new}})
        assert flags() == (True, False)


@pytest.mark.parametrize("on", [True, False])
def test_both_flags_with_the_database_on(moved_pg, quiet, on):
    cfg = config.load()
    modules.native_settings(cfg)      # the settings go to the database, as on an installed Hub
    config.save(cfg)
    put(not on, not on)
    ops_storage._general_group({"values": {"web.public_changes": on}})
    assert flags() == (on, on)
    assert security_limits.public_state(config.load()) == ("on" if on else "off")


def _run(monkeypatch, capsys, *command, script="") -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(script))
    assert cli.main([*command, "--numbered"] if command == ("config",) else list(command)) == 0
    return " ".join(capsys.readouterr().out.split())


def test_the_command_line(monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: True)
    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "web": True, "server": True}
    config.save(cfg)
    said = _run(monkeypatch, capsys, "config", "set", "web.printer_changes", "on")
    assert "web.public_changes" in said and said.count("Saved:") == 1 and flags() == (True, False)
    assert "On for printers only" in _run(monkeypatch, capsys, "config", "show")
    assert _run(monkeypatch, capsys, "config", "get", "web.public_changes").endswith("false")
    assert "Unchanged" not in _run(monkeypatch, capsys, "config", "set", "web.public_changes", "off")
    assert flags() == (False, False)
    _run(monkeypatch, capsys, "config", "set", "web.public_changes", "on")
    assert flags() == (True, True)
    _run(monkeypatch, capsys, "config", "set", "web.printer_changes", "off")
    assert flags() == (False, False)


def test_the_menu_keeps_off_through_a_switch_on_and_off_again():
    put(True, False)

    class Ui:                                            # answers "Turn off" in the list and yes to every question
        def say(self, *a):
            pass

        def choose(self, *a):
            return ("open", 1)

        def yesno(self, *a):
            return True

    menu = config_menu._ConfigMenu(config.load(), Ui())
    item = config_items._security("changes", "public_changes", "bool", "web.public_changes")
    for staged in (False, True, False):
        menu.edit(item)
        assert menu.staged == {"changes": staged}
        assert not menu.printers_only(item)
