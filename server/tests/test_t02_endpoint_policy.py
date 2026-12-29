"""AT02-7. Policy decisions with a disposable Linux authority and PostgreSQL."""
import os
import time

import pytest

from test_datastore_conn import authority, bound  # noqa: F401 - Linux PostgreSQL fixtures
from test_t02_endpoint_decisions import _hub, _listen, _record
from fakes.hub_settings import NATIVE
from spoolwarden import config, datastore_mode as dm, enterprise
from spoolwarden.enterprise import policy, store
from spoolwarden.profiles import statexml
from spoolwarden.setup_page import proxy


SESSION = "/setup/api/enterprise/sessions"  # where a signed-out client gets its sign-in challenge
ME = "/setup/api/auth/me"  # who the client is signed in as
# the addresses that list the second-factor providers
FACTORS = ("/setup/api/auth/factors/available", "/auth/factors/available", "/api/auth/factors/available")


def _healthy(hub, phase):
    me = hub.get(ME)
    assert me.status_code == 200 and _record(phase, me) == {"authenticated": False, "user": None}
    challenge = hub.get(SESSION)
    body = _record(phase, challenge)
    assert challenge.status_code == 401 and (body.get("login_required") or body.get("field") == "code")
    providers = {}
    for path in FACTORS:
        response = hub.get(path)
        answer = _record(phase, response)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        providers[path] = [provider["id"] for provider in answer["providers"]]
        assert providers[path]
    assert providers[FACTORS[0]] == providers[FACTORS[1]]
    return providers


def _outage(hub, mode, fault, timing):
    # The Setup policy gate runs before the inner handler. The device factor route has its own store check.
    assert enterprise.auth_enabled(on=False)
    for path in ("/setup/api/state", ME, SESSION, "/auth/me", *FACTORS):
        response = hub.get(path)
        body = _record(f"{mode} {timing} {fault}", response)
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert "providers" not in body and "sessions" not in body and "authenticated" not in body
        assert body["error"] == body["code"] == "ent_db_unavailable" and body["message"]
        assert body["reason"] == "recovery_required"
        assert body["mode"] == mode and "modules apply" in body["action"]


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name == "nt", reason="The Windows Hub is fixed HOME and has no Linux authority record")
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.LEGACY_SPLIT])
def test_policy_round_trip(mode, bound, pg_cluster, tmp_path, monkeypatch, provision_audit_parent):
    """One outage per mode. The two damaged cold starts have no listener and no HTTP grade."""
    from at02.endpoint_cases import _lose_settings

    if mode == dm.LEGACY_SPLIT:
        dm.record_path().write_bytes(dm.render(dm.Record(mode=mode)))
        dm.forget_cache()
    assert dm.read_mode().mode == mode
    original = dm.record_path().read_bytes()
    for key in ("BACKUPS", "SETUP_RUN", "WEB_STATE"):
        monkeypatch.setenv("FK_" + key, str(tmp_path / key.lower()))
    monkeypatch.setenv("SPOOLWARDEN_SETUP_SOCKET", str(tmp_path / "unused.sock"))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "inventory.db"))
    provision_audit_parent()
    settings = config.paths().etc / "config.xml"
    cfg = {**NATIVE, "modules": {"server": True, "enterprise": True},
           "web": {"lan": ["127.0.0.0/8"]}}
    if mode == dm.ENTERPRISE_PG:      # the database holds the settings, the file the bootstrap keys
        config.save(cfg)
        (settings.parent / "config.json").unlink()      # else a lost config.xml is read from it
        saved = statexml.dumps("config", config.split_bootstrap(cfg)[0])
    else:
        saved = statexml.dumps("config", cfg)
    settings.write_bytes(saved)
    store.reset_for_tests()
    current = policy.load_policy(apply_break_glass=False, allow_empty=True)
    current["toggles"].update(local_accounts=True, multiuser_login=True, rbac=True)
    policy.save_policy(current)
    public = policy.public_policy()
    assert {"multiuser_login", "rbac"} <= set(public.toggles_on)
    with _listen(_hub()) as retained:
        expected = _healthy(retained, "current")
        store.reset_for_tests()
        pg_cluster.stop(mode="fast")
        try:
            assert not pg_cluster.is_running()
            # Consume only a fresh policy decision once the ordinary proxy cache has expired.
            time.sleep(max(0, proxy._proxy_cache["until"] - time.monotonic()))
            for fault in ("missing", "no_modules", "damaged"):
                _lose_settings(fault)
                _outage(retained, mode, fault, "retained")
                if fault != "damaged":
                    with _listen(_hub()) as cold:
                        _outage(cold, mode, fault, "cold")
                settings.write_bytes(saved)
        finally:
            settings.write_bytes(saved)
            pg_cluster.start()
        time.sleep(max(0, proxy._proxy_cache["until"] - time.monotonic()))
        assert _healthy(retained, "restored") == expected
        assert policy.public_policy() == public
    store.reset_for_tests()
    with _listen(_hub()) as fresh:
        assert _healthy(fresh, "new Hub") == expected
        assert policy.public_policy() == public
    assert dm.record_path().read_bytes() == original
