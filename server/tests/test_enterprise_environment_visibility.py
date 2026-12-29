"""Manual drying activity remains conditional on the current account and nested inventory visibility."""
import uuid
from datetime import datetime, timedelta, timezone

import enterprise_seal
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, setup_page
from spoolwarden.enterprise import policy, rbac, sessions, users
from test_enterprise_users_sessions import enterprise_env  # noqa: F401 -- isolated PostgreSQL role authority
from test_nested_inventory_visibility import selected_workshop, upstream_workshop  # noqa: F401 -- selected transports


@pytest.mark.parametrize("selected_workshop", ["native"], indirect=True)
def test_role_and_current_nested_spool_visibility(enterprise_env, selected_workshop, monkeypatch):
    exercise_drying_visibility(selected_workshop, monkeypatch)


def _configure_workshop(selected_workshop, monkeypatch):
    backend, endpoint = selected_workshop
    cfg = config.load()
    cfg.update(inventory_backend=backend, spoolman_url=endpoint)
    cfg["modules"].update(server=True, environment_monitoring=True)
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    return endpoint


def exercise_drying_visibility(selected_workshop, monkeypatch):
    endpoint = _configure_workshop(selected_workshop, monkeypatch)
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rule)
    rbac.create_role("dryer_operator", "Drying operator", sections={"spools": rbac.RW, "analytics": rbac.RO, "system": rbac.RO})
    owner = users.create_user("dryer-owner", "dryer_operator", password="workshop-pass-12345")
    token, _ = enterprise_seal.mint_test_session(owner)
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    base = "https://workshop-hub:8710"
    path = "/setup/api/environment/drying"
    with TestClient(app, base_url=base, client=("127.0.0.1", 5000)) as hub:
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        hub.headers.update({"Origin": base})
        listing = hub.get(path)
        assert listing.status_code == 200, listing.text
        body = {"id": str(uuid.uuid4()), "authority": listing.json()["authority"], "action": "start",
                "temperature_kind": "unknown", "spool_ids": [1]}
        for hidden in (2, 3):
            assert hub.post(path, json={**body, "spool_ids": [1, hidden]}).status_code == 404
        started = hub.post(path, json=body)
        assert started.status_code == 200, started.text
        assert hub.get(path).json()["sessions"] == [started.json()]
        end = {**body, "action": "end", "state": "completed", "confirmed": True}
        httpx.patch(endpoint + "/api/v1/filament/1", json={"vendor_id": 2}).raise_for_status()
        assert hub.get(path).json()["total"] == 0
        reviewed = hub.get("/setup/api/environment/review", params={"authority": body["authority"], "spool_id": 1})
        assert reviewed.status_code == 404, reviewed.text
        assert hub.post(path, json=end).status_code == 404
        httpx.patch(endpoint + "/api/v1/filament/1", json={"vendor_id": 1}).raise_for_status()
        assert hub.get(path).json()["sessions"][0]["state"] == "in_progress"
        rbac.update_role("dryer_operator", sections={"spools": rbac.NA})
        # Replacing section grants re-inserts nonzero settings/analytics grants. The database ends existing sessions.
        assert sessions.validate_session(token, touch=False, process="service") is None
        assert hub.get(path).status_code == 401
        fresh, _ = enterprise_seal.mint_test_session(owner)
        hub.cookies.set(sessions.SESSION_COOKIE, fresh)
        assert sessions.validate_session(fresh, touch=False, process="service")["user_id"] == owner["id"]
        assert hub.get(path).status_code == 403
        assert hub.post(path, json=end).status_code == 403


@pytest.mark.parametrize("selected_workshop", ["native"], indirect=True)
def test_workshop_environment_survives_multiuser_and_sensor_reenrollment(
    enterprise_env, selected_workshop, monkeypatch,
):
    from spoolwarden import pairing
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.plugins.environment_monitoring import manual, observations
    from spoolwarden.telemetry import configured_registry
    from spoolwarden.telemetry_history import TelemetryHistory
    from spoolwarden.telemetry_ingress import IngressConflict

    _configure_workshop(selected_workshop, monkeypatch)
    monkeypatch.setattr(pairing, "devices", lambda: [{"id": "cabinet", "name": "Cabinet", "type": "station", "version": "1.2"}])

    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=False, local_accounts=True, mfa_require_admins=False,
                           rbac=True, setup_code_fallback=False)
    policy.save_policy(rule)
    administrator = users.create_user("environment-admin", "administrator", password="workshop-pass-12345")
    rbac.create_role("dryer_operator", "Drying operator", sections={"spools": rbac.RW, "analytics": rbac.RO, "system": rbac.RO})
    operator = users.create_user("environment-operator", "dryer_operator", password="workshop-pass-12345")
    bystander = users.create_user("environment-bystander", "dryer_operator", password="workshop-pass-12345")
    disabled = users.create_user("environment-disabled", "dryer_operator", password="workshop-pass-12345")
    users.update_user(disabled["id"], active=False)
    authority = authority_id(config.load())
    fields = {"spool_ids": [1], "temperature_kind": "unknown"}
    workshop = manual.start(manual.path_for("workshop", authority), str(uuid.uuid4()), manual.properties(fields))
    personal = manual.start(manual.path_for("user:" + operator["id"], authority), str(uuid.uuid4()), manual.properties(fields))

    before = datetime.now(timezone.utc) - timedelta(minutes=10)
    form = {"device": "cabinet", "location": "Workshop cabinet", "firmware": "1.2", "model": "AHT20",
            "reference": "fixture", "calibrated_at": before.isoformat(), "min_c": 0, "max_c": 60,
            "min_rh": 0, "max_rh": 100, "revision": 0}
    initial = observations.enroll("cabinet", "workshop", form, {"cabinet"}, now=before)
    history = TelemetryHistory(configured_registry())
    sample = {"epoch": initial["epoch"], "sequence": 1, "quality": "valid", "firmware": "1.2",
              "temperature_c": 20, "humidity_pct": 52, "sample_age_s": 0}
    assert observations.ingest("cabinet", sample, history) == 1

    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    base = "https://workshop-hub:8710"
    drying = "/setup/api/environment/drying"
    sensors = "/setup/api/environment/sensors"
    with TestClient(app, base_url=base, client=("127.0.0.1", 5000)) as hub:
        hub.headers.update({"Origin": base})
        assert hub.get(drying).json()["sessions"] == [workshop]
        rule["toggles"]["multiuser_login"] = True
        policy.save_policy(rule)
        token, _ = enterprise_seal.mint_test_session(operator)
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        assert hub.get(drying).json()["sessions"] == [personal]
        assert hub.get(drying, params={"scope": "workshop"}).status_code == 403
        visible = hub.get(sensors).json()
        assert visible["stations"] == [] and visible["bindings"] == []

        token, _ = enterprise_seal.mint_test_session(administrator)
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        assert hub.get(drying).json()["sessions"] == []
        assert hub.get(drying, params={"scope": "workshop"}).json()["sessions"] == [workshop]
        rebound = hub.post(sensors, params={"scope": "workshop"}, json={**form, "reenroll": True, "revision": 1})
        assert rebound.status_code == 200, rebound.text
        epochs = [row["epoch"] for row in rebound.json()["bindings"]]
        assert len(epochs) == 2 and epochs[0] == initial["epoch"] and len(set(epochs)) == 2

        transfer = sensors + "/transfer?scope=workshop"
        body = {"device": "cabinet", "revision": 2, "epoch": epochs[1],
                "target_user_id": operator["id"], "confirm": True, "code": ""}
        operator_token, _ = enterprise_seal.mint_test_session(operator)
        hub.cookies.set(sessions.SESSION_COOKIE, operator_token)
        assert hub.post(transfer, json=body).status_code == 403
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        for target in (str(uuid.uuid4()), disabled["id"]):
            assert hub.post(transfer, json={**body, "target_user_id": target}).status_code in (400, 404)
        assert hub.post(transfer, json={**body, "confirm": False}).status_code == 400
        assert hub.post(transfer, json={**body, "revision": 1}).status_code == 409
        assert hub.post(transfer, json={**body, "epoch": epochs[0]}).status_code == 409
        assert observations.station_enrollment("cabinet") == epochs[1]

        moved = hub.post(transfer, json=body)
        assert moved.status_code == 200, moved.text
        assert hub.post(transfer, json=body).status_code == 409
        active = observations.station_enrollment("cabinet")
        assert active and active not in epochs
        with pytest.raises(IngressConflict):
            observations.ingest("cabinet", {**sample, "epoch": epochs[1]}, history)
        assert observations.ingest("cabinet", {**sample, "epoch": active, "humidity_pct": 77}, history) == 1
        detail = hub.get(sensors, params={"scope": "workshop", "device": "cabinet"}).json()
        assert detail["bindings"] == rebound.json()["bindings"]
        assert [row["raw_humidity_pct"] for row in detail["observations"]] == [52]
        assert detail["daily"] == [] and detail["battery"] is None
        assert hub.get(drying, params={"scope": "workshop"}).json()["sessions"] == [workshop]

        other_token, _ = enterprise_seal.mint_test_session(bystander)
        hub.cookies.set(sessions.SESSION_COOKIE, other_token)
        hidden = hub.get(sensors).json()
        assert hidden["stations"] == [] and hidden["bindings"] == []
        assert hub.get(sensors, params={"device": "cabinet"}).status_code == 404
        assert hub.get(sensors, params={"scope": "workshop", "device": "cabinet"}).status_code == 403

        rule["toggles"]["multiuser_login"] = False
        policy.save_policy(rule)
        # The stale Enterprise cookie must not select personal records after the mode change.
        assert hub.get(sensors, params={"device": "cabinet"}).json() == detail
        assert observations.station_enrollment("cabinet") == active
        assert hub.get(drying).json()["sessions"] == [workshop]
        assert hub.get(drying, params={"scope": "user:" + operator["id"]}).status_code == 400
        rule["toggles"]["multiuser_login"] = True
        policy.save_policy(rule)
        token, _ = enterprise_seal.mint_test_session(operator)
        hub.cookies.set(sessions.SESSION_COOKIE, token)
        assert hub.get(drying).json()["sessions"] == [personal]
        own = hub.get(sensors, params={"device": "cabinet"}).json()
        assert [(row["revision"], row["epoch"]) for row in own["bindings"]] == [(3, active)]
        assert own["daily"] == []
        assert [row["raw_humidity_pct"] for row in own["observations"]] == [77]
