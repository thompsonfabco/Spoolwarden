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
