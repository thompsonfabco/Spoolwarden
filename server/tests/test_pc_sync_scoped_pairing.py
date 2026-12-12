"""Paired PC identity and Enterprise user authorization through the mounted sync API."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from fakes.hub_settings import NATIVE
from spoolwarden import config, envnames, pairing
from spoolwarden.api import create_app, middleware
from spoolwarden.enterprise import policy
from spoolwarden.profiles import builds
from test_print_management_ownership import _login


def _hub(tmp_path, monkeypatch, *, enterprise):
    for name in ("etc", "state", "opt"):
        path = tmp_path / name
        path.mkdir(exist_ok=True)
        monkeypatch.setenv(envnames.NEW_PREFIX + name.upper(), str(path))
    pairing.make_cert("pc-sync-test", [], config.paths().etc)
    config.save({**NATIVE, "modules": {"server": True, "presets": True, "enterprise": enterprise}})
    enabled = frozenset({"server", "presets", "enterprise"} if enterprise else {"server", "presets"})
    return TestClient(create_app(sm=object(), enabled_modules=enabled))


def _pair(*, scoped=True):
    token = pairing.redeem_code(pairing.issue("test device", scope=pairing.PC_SYNC_SCOPE if scoped else None).code)
    return token, pairing.check(token)


def _bearer(token, *, pc=None):
    headers = {"Authorization": f"Bearer {token}"}
    if pc is not None:
        headers["X-Spoolwarden-PC"] = pc
    return headers


def _enable_multiuser(pg_store):
    with pg_store["helper"].write.helper() as tx:
        settings = policy.load_policy(tx=tx, apply_break_glass=False)
        settings["toggles"].update(multiuser_login=True, allow_legacy_device_tokens=False)
        policy.save_policy(settings, tx=tx)


def test_pc_scope_keeps_home_pairing_working(tmp_path, monkeypatch):
    with _hub(tmp_path, monkeypatch, enterprise=False) as hub:
        token, ident = _pair()
        assert hub.get("/api/sync/state", headers=_bearer(token)).json()["you"] == ident
        assert hub.get("/api/info", headers=_bearer(token)).status_code == 200
        assert hub.get("/api/spools", headers=_bearer(token)).status_code == 403


def test_x0082_x0397_mounted_sync_pairing_user_owner_and_revocation(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        _login(cur, "pc-admin", "administrator")
        _, sync_user = _login(cur, "pc-user", "sync")
        _, new_session = _login(cur, "pc-user-unverified", "sync")
        _, viewer = _login(cur, "pc-readonly", "viewer")
    with _hub(tmp_path, monkeypatch, enterprise=True) as hub:
        _enable_multiuser(pg_store)
        first, first_id = _pair()
        second, _second_id = _pair()
        untyped, _ = _pair(scoped=False)

        probe = hub.get("/api/sync/state?pairing=1", headers=_bearer(first))
        assert probe.status_code == 200, probe.text
        assert probe.json() == {"you": first_id, "login_required": True}
        assert hub.get("/api/sync/state?pairing=1&exports=1", headers=_bearer(first)).json()["error"] == "pc_login_required"
        assert hub.get("/api/sync/state", headers=_bearer(first)).json()["error"] == "pc_login_required"
        assert hub.get("/api/spools", headers=_bearer(first)).status_code == 403
        assert hub.get("/api/sync/state", headers=_bearer(new_session)).json()["error"] == "pc_repair_required"
        viewer_write = hub.post(
            "/api/sync/heartbeat", headers=_bearer(viewer, pc=first), json={"outcome": "studio_running"},
        )
        assert viewer_write.status_code == 403
        assert hub.get("/api/sync/state", headers=_bearer(sync_user, pc=untyped)).json()["error"] == "pc_repair_required"

        # Seed the Hub's real owner record, as populated by the first successful upload.
        builds._write_json(builds._live() / "meta.json", {"owner": first_id})
        resolved = hub.get("/api/sync/state", headers=_bearer(sync_user, pc=first))
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["you"] == resolved.json()["owner"] == first_id
        assert hub.get("/api/sync/state", headers=_bearer(sync_user)).json()["you"] == first_id

        heartbeat = {"outcome": "studio_running"}
        assert hub.post("/api/sync/heartbeat", headers=_bearer(sync_user, pc=first), json=heartbeat).status_code == 200
        foreign = hub.post("/api/sync/heartbeat", headers=_bearer(new_session, pc=second), json=heartbeat)
        assert foreign.status_code == 409
        assert foreign.json()["error"] == "other_pc"

        assert pairing.revoke(first_id)
        for headers in (_bearer(sync_user, pc=first), _bearer(sync_user)):
            reply = hub.get("/api/sync/state", headers=headers)
            assert reply.status_code == 401 and reply.json()["error"] == "pc_repair_required"


def test_x0082_legacy_device_proof_requires_a_server_recorded_owner(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        _login(cur, "pc-admin-legacy", "administrator")
        _, user = _login(cur, "pc-user-legacy", "sync")
        _, single_legacy = _login(cur, "pc-user-single-legacy", "sync")
    with _hub(tmp_path, monkeypatch, enterprise=True) as hub:
        _enable_multiuser(pg_store)
        token, ident = _pair(scoped=False)
        other, other_id = _pair(scoped=False)
        builds._write_json(builds._live() / "meta.json", {"owner": ident})
        wrong = hub.get("/api/sync/state", headers={**_bearer(user, pc=other), "X-Spoolwarden-Client": "slicer-sync/0.8.2"})
        assert wrong.json()["error"] == "pc_repair_required"
        ok = hub.get("/api/sync/state", headers=_bearer(user, pc=token))
        assert ok.status_code == 200 and ok.json()["you"] == ident

        assert hub.get("/api/sync/state", headers=_bearer(single_legacy, pc=token)).status_code == 200
        assert hub.get("/api/sync/state", headers=_bearer(single_legacy)).status_code == 200

        # A copied session that is proven by two PCs requires explicit proof on future requests.
        builds._write_json(builds._live() / "meta.json", {"owner": other_id})
        assert hub.get("/api/sync/state", headers=_bearer(user, pc=other)).status_code == 200
        assert hub.get("/api/sync/state", headers=_bearer(user)).json()["error"] == "pc_repair_required"
        assert pairing.revoke(ident)
        assert hub.get("/api/sync/state", headers=_bearer(user)).json()["error"] == "pc_repair_required"
        denied_after_revoke = hub.get("/api/sync/state", headers=_bearer(single_legacy))
        assert denied_after_revoke.status_code == 401
        assert denied_after_revoke.json()["error"] == "pc_repair_required"



def test_x0082_custom_device_policy_checks_fresh_and_cached_proofs(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        _login(cur, "pc-admin-policy", "administrator")
        _, user = _login(cur, "pc-user-policy", "sync")

    class PairedPolicy:
        allow_pc = False  # Test-controlled policy decision for this paired device.

        def check_api_access(self, caller, _rule):
            if caller["type"] == "device":
                assert caller["scope"] == pairing.PC_SYNC_SCOPE and caller["paired"]
                return self.allow_pc, "pc_policy_denied"
            return True, "ok"

    with _hub(tmp_path, monkeypatch, enterprise=True) as hub:
        _enable_multiuser(pg_store)
        pc, ident = _pair()
        authorizer = PairedPolicy()
        providers = middleware.get_providers()
        monkeypatch.setattr(middleware, "get_providers", lambda: SimpleNamespace(
            auth=providers.auth, authorization=authorizer, audit_sink=providers.audit_sink,
        ))

        assert hub.get("/api/sync/state?pairing=1", headers=_bearer(pc)).json()["error"] == "pc_policy_denied"
        denied = hub.get("/api/sync/state", headers=_bearer(user, pc=pc))
        assert denied.status_code == 403 and denied.json()["error"] == "pc_policy_denied"
        assert hub.get("/api/sync/state", headers=_bearer(user)).json()["error"] == "pc_repair_required"

        authorizer.allow_pc = True
        allowed = hub.get("/api/sync/state", headers=_bearer(user, pc=pc))
        assert allowed.status_code == 200 and allowed.json()["you"] == ident
        assert hub.get("/api/sync/state", headers=_bearer(user)).json()["you"] == ident

        authorizer.allow_pc = False
        cached = hub.get("/api/sync/state", headers=_bearer(user))
        assert cached.status_code == 403 and cached.json()["error"] == "pc_policy_denied"


@pytest.mark.parametrize("enterprise", [False, True], ids=["home", "enterprise-single-user"])
def test_custom_paired_device_already_authorized_with_multiuser_off(pg_store, tmp_path, monkeypatch, enterprise):
    with _hub(tmp_path, monkeypatch, enterprise=enterprise) as hub:
        providers = middleware.get_providers()
        device = {"type": "device", "id": "custom-pc", "role": "device", "paired": True}
        custom = SimpleNamespace(authenticate_request=lambda _request: device)
        monkeypatch.setattr(middleware, "get_providers", lambda: SimpleNamespace(
            auth=custom, authorization=providers.authorization, audit_sink=providers.audit_sink,
        ))
        result = hub.get("/api/sync/state")
        assert result.status_code == 200 and result.json()["you"] == "custom-pc"
