"""RTA-X0045: an observation from a station whose sensor firmware changed is refused with a typed 409."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from spoolwarden import config, telemetry_ingress
from spoolwarden.api import routes_intake
from spoolwarden.plugins.environment_monitoring import observations as obs


@pytest.fixture
def binding(monkeypatch, tmp_path):
    """One enrolled station sensor with firmware 1.2."""
    for name, folder in (("state", tmp_path), ("etc", tmp_path / "etc")):
        monkeypatch.setenv(f"FK_{name.upper()}", str(folder))
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "native", "modules": {"server": True, "environment_monitoring": True}})
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    form = {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": (at - timedelta(days=1)).isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100}
    return obs.enroll("station1", "workshop", form, {"station1"}, now=at)


def _sample(binding, **extra):
    return {"sequence": 17, "epoch": binding["epoch"], "quality": "valid", "temperature_c": 20, "humidity_pct": 50,
            "sample_age_s": 4, "firmware": "1.2", **extra}


def test_hub_uses_enrolled_version_instead_of_client_header_and_ignores_unchanged_save(binding, monkeypatch):
    from spoolwarden.plugins.environment_monitoring import hub

    monkeypatch.setattr(hub.pairing, "devices", lambda: [
        {"type": "station", "id": "station1", "name": "Bench", "version": "9.9"},
        {"type": "station", "id": "other", "name": "Spare", "version": "2.0"},
    ])
    audits = []
    page = SimpleNamespace(guard=lambda fn, **kw: fn, audit=lambda request, text: audits.append(text))
    request = SimpleNamespace(state=SimpleNamespace(), query_params={})
    handlers = {method: fn for path, fn, method in hub.routes(page) if path == "/environment/sensors"}
    data = asyncio.run(handlers["GET"](request, {}))
    assert [row["version"] for row in data["stations"]] == ["1.2", "2.0"]

    form = {**binding, **binding["calibration"], "calibrated_at": binding["calibration"]["calibrated_at"][:10]}
    result = asyncio.run(handlers["POST"](request, form))
    assert len(result["bindings"]) == 1
    assert obs.bindings("workshop") == [binding]
    assert not audits
    with pytest.raises(hub.Refused) as refused:
        asyncio.run(handlers["POST"](request, {**form, "firmware": "9.9"}))
    assert refused.value.status == 409
    assert obs.bindings("workshop") == [binding]
    result = asyncio.run(handlers["POST"](request, {**form, "location": "Second cabinet"}))
    assert result["bindings"][-1]["revision"] == 2
    assert len(audits) == 1


def test_x0045_a_changed_firmware_is_a_typed_refusal(binding):
    with pytest.raises(telemetry_ingress.IngressConflict) as err:
        obs.normalize(binding, _sample(binding, firmware="1.3"), received=datetime.now(timezone.utc).timestamp())
    assert err.value.code == "firmware_changed"
    with pytest.raises(telemetry_ingress.IngressConflict) as err:
        obs.normalize(binding, _sample(binding, epoch="other"), received=datetime.now(timezone.utc).timestamp())
    assert err.value.code == "sensor_identity_changed"


def test_x0045_the_route_answers_409_with_the_code_not_the_generic_400(monkeypatch):
    class Ingress:
        def record(self, device, body):
            raise telemetry_ingress.IngressConflict("firmware_changed")

    async def body(_request, cap=None):
        return {"environment_observation": {}}

    monkeypatch.setattr(routes_intake, "_json", body)
    monkeypatch.setattr(routes_intake, "get_ctx", lambda _request: SimpleNamespace(station_ingress=Ingress()))
    monkeypatch.setattr(routes_intake.demo, "is_on", lambda: False)
    request = SimpleNamespace(state=SimpleNamespace(paired_device_id="station1", paired_device_scope="station"))
    response = asyncio.run(routes_intake.station_telemetry(request))
    assert response.status_code == 409
    assert json.loads(response.body)["error"] == "firmware_changed"
