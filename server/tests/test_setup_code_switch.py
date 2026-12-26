"""The switch for the setup code (`security.require_code`): off, the Hub page works without the code while Enterprise is
off; the home network, Host and Origin checks, the typed code for turning it off and for trusting a computer stay. Its
page is in test_hub_security_group.py."""
from __future__ import annotations

import pytest

from spoolwarden import config, datastore_mode, security_limits, setup_code, trusted
from spoolwarden.cli import cmd_config, cmd_core, context
from spoolwarden.helper import access as helper_access, ops_storage, protocol as helper_protocol
from test_setup_page import AWAY, BASE, CODE, H, client, env, helper, make, manager, post  # noqa: F401

KEY = "security.require_code"                  # the switch
WRONG = "00000000"                             # a setup code that is not CODE
STATION = "http://station.example.com:5003"    # a setting's new value
NOBODY = "203.0.113.7"                         # not a home address


@pytest.fixture
def app(env, helper, manager):
    return make(env, helper, manager)


def _set(value) -> None:
    """A value written into the settings as a hand edit or a restore would, with no check."""
    cfg = config.load()
    cfg["security"] = {**cfg["security"], "require_code": value}
    config.save(cfg)


def _drop() -> None:
    cfg = config.load()
    cfg["security"] = {k: v for k, v in cfg["security"].items() if k != "require_code"}
    config.save(cfg)


def _saved_switch():
    return config.load()["security"].get("require_code")


def _change(c, code=None):
    return post(c, "settings", {"key": "station.url", "value": STATION}, code=code)


def _switch(c, on, code=None, group=False):
    body = {"values": {KEY: on}} if group else {"key": KEY, "value": on}
    return post(c, "settings/general", body, code=code)


def test_the_code_is_asked_unless_the_saved_value_is_false(app):
    c = client(app)
    assert security_limits.code_asked(False) and _change(c).status_code == 403
    for value in (True, "false", 0, None):
        _set(value)
        assert security_limits.code_asked(False), value
        assert _change(c).status_code == 403, value
    _drop()
    assert security_limits.code_asked(False) and _change(c).status_code == 403
    _set(False)
    assert not security_limits.code_asked(False)
    assert _change(c).status_code == 200


def test_off_changes_go_through_and_a_wrong_code_is_not_counted(app, helper):
    _set(False)
    c = client(app)
    assert _change(c).status_code == 200
    assert post(c, "key", {"key": "sk-ant-EXAMPLE"}, code=None).status_code == 200
    for _ in range(12):
        assert _change(c, code=WRONG).status_code == 200
    assert post(c, "code/check", {}, code=None).status_code == 200
    state = c.get("/setup/api/state").json()
    assert state["code_asked"] is False and state["code_set"] is True
    assert not state.get("printers_redacted")
    _set(True)      # the wrong codes sent while it was off used up no tries
    assert _change(c, code=CODE).status_code == 200


def test_off_keeps_the_home_network_host_and_origin_checks(app):
    _set(False)
    assert _change(client(app, who=(NOBODY, 50000))).status_code == 403
    assert _change(client(app, who=AWAY)).status_code == 403
    assert _change(client(app, base="https://evil.example.com:8710")).status_code >= 400
    body = {"key": "station.url", "value": STATION}
    for headers in ({"Origin": "https://evil.example.com"}, {}):
        assert client(app).post("/setup/api/settings", json=body, headers=headers).status_code == 403
    assert config.load()["station"]["url"] != STATION


def test_off_a_backup_starts_and_a_restore_still_needs_the_typed_word(app):
    _set(False)
    c = client(app)
    r = post(c, "job", {"name": "backup"}, code=None)
    assert r.status_code == 200, r.text
    r = post(c, "job", {"name": "restore", "confirm": "yes", "sha256": "0" * 64}, code=None)
    assert r.status_code == 400, r.text


def test_off_printer_changes_go_through(app, helper):
    _set(False)
    r = post(client(app), "printers", {"ip": "192.0.2.40", "access_code": "12345678", "serial": "0948ZZ0A0000001"}, code=None)
    assert r.status_code != 403, r.text


@pytest.mark.parametrize("group", [False, True])
def test_turning_off_takes_the_typed_code(app, group):
    c = client(app)
    assert _switch(c, False, group=group).status_code == 403
    assert _switch(c, False, code=WRONG, group=group).status_code == 403
    assert post(c, "trust", {}, code=CODE).status_code == 200      # the client now holds the trusted computer's cookie
    assert trusted.COOKIE in c.cookies
    r = _switch(c, False, group=group)
    assert r.status_code == 403 and _saved_switch() is True, r.text
    r = _switch(c, False, code=CODE, group=group)
    assert r.status_code == 200, r.text
    assert _saved_switch() is False


@pytest.mark.parametrize("group", [False, True])
def test_turning_on_needs_no_code_and_the_next_change_does(app, group):
    _set(False)
    c = client(app)
    r = _switch(c, True, group=group)
    assert r.status_code == 200, r.text
    assert _saved_switch() is True
    assert _change(c).status_code == 403 and _change(c, code=CODE).status_code == 200


def test_off_no_computer_is_trusted_without_the_typed_code(app):
    _set(False)
    c = client(app)
    for code in ("", WRONG):
        assert c.post("/setup/api/trust", json={"code": code}, headers=H).status_code == 403
    assert trusted.listing() == [] and trusted.COOKIE not in c.cookies
    _set(True)
    assert trusted.listing() == [] and _change(c).status_code == 403


def test_off_a_new_code_is_neither_offered_nor_taken_without_the_typed_code(app):
    _set(False)
    c = client(app)
    for code in ("", WRONG):
        assert post(c, "setup-code/new", {}, code=code).status_code == 403
    r = post(c, "setup-code/use", {"new": "8765-4321", "expires": 2_000_000_000, "proof": "0" * 64}, code="")
    assert r.status_code == 403, r.text
    offer = post(c, "setup-code/new", {}, code=CODE)
    assert offer.status_code == 200, offer.text
    taken = {k: offer.json()[k] for k in ("new", "expires", "proof")}
    assert post(c, "setup-code/use", taken, code=CODE).status_code == 200


@pytest.mark.parametrize("modules_have_enterprise", [False, True])
def test_with_enterprise_on_a_stored_off_does_not_count(env, monkeypatch, modules_have_enterprise):
    _set(False)
    if modules_have_enterprise:
        cfg = config.load()
        cfg["modules"]["enterprise"] = True
        config.save(cfg)
    monkeypatch.setattr(helper_access, "_is_enterprise_request", lambda: True)
    assert security_limits.code_asked(True)
    with pytest.raises(helper_protocol.Refused):
        helper_access._access({"op": "backup_now", "client": "192.0.2.20"})


def test_unreadable_settings_ask_the_code(env, monkeypatch):
    _set(False)
    def broken():
        raise OSError("unreadable")
    monkeypatch.setattr(config, "load", broken)
    assert security_limits.code_asked(False)


@pytest.mark.parametrize("root", [True, False])
def test_config_set_needs_root(env, monkeypatch, capsys, root):
    monkeypatch.setattr(context, "_is_root", lambda: root)
    monkeypatch.setattr(context, "_no_systemd", lambda: False)
    rc = cmd_config.cmd_config_set(KEY, "off")
    out = capsys.readouterr()
    if not root:
        assert rc != 0 and _saved_switch() is True
        return
    assert rc == 0 and _saved_switch() is False and "without signing in" in out.out
    assert cmd_core.cmd_setup_code(False) == 0
    assert "does not ask for the setup code" in capsys.readouterr().out
    assert cmd_config.cmd_config_set(KEY, "on") == 0 and _saved_switch() is True


def test_where_the_database_mode_forces_enterprise_a_stored_off_does_not_count(env, monkeypatch):
    """ENTERPRISE_PG and the states like it: no module flag, the helper's own check says Enterprise."""
    _set(False)
    monkeypatch.setattr(datastore_mode, "enterprise_auth_forced", lambda: True)
    with pytest.raises(helper_protocol.Refused):
        helper_access._access({"op": "backup_now", "client": "192.0.2.20"})


@pytest.mark.parametrize("forced", [False, True])     # Enterprise by its module flag, or forced by the database mode
def test_config_set_does_not_turn_the_code_off_with_enterprise_on(env, monkeypatch, capsys, forced):
    monkeypatch.setattr(context, "_is_root", lambda: True)
    if forced:
        monkeypatch.setattr(datastore_mode, "enterprise_auth_forced", lambda: True)
    else:
        cfg = config.load()
        cfg["modules"]["enterprise"] = True
        config.save(cfg)
    assert cmd_config.cmd_config_set(KEY, "off") != 0
    out = capsys.readouterr()
    assert "is set by Enterprise policy" in out.err and "without signing in" not in out.out
    assert _saved_switch() is True


@pytest.mark.parametrize("op,req", [("_general", {"key": KEY, "value": False}),
                                    ("_general_group", {"values": {KEY: False}})])
def test_the_helper_does_not_turn_the_code_off_with_enterprise_on(env, monkeypatch, op, req):
    monkeypatch.setattr(ops_storage, "_is_enterprise_request", lambda: True)
    with pytest.raises(helper_protocol.Refused, match="is set by Enterprise policy"):
        getattr(ops_storage, op)(req)
    assert _saved_switch() is True
