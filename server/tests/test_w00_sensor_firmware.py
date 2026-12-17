"""X0045 firmware proof at the station hello and telemetry routes."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from spoolwarden import config, demo, event_sink, operational_state, pairing, telemetry, telemetry_ingress
from spoolwarden.api import routes_intake as routes
from spoolwarden.plugins.environment_monitoring import observations as obs
from spoolwarden.telemetry_history import TelemetryHistory

# A newer station checking in with its certificate fingerprint.
HELLO = {"fp": "ab" * 32, "port": "443", "version": "1.3"}
# A valid sensor sample without identity or timing metadata.
AIR = {"quality": "valid", "temperature_c": 20, "humidity_pct": 50}


def _pair():
    token = pairing.redeem_code(pairing.issue("station", scope="station").code)
    device, scope = pairing.authorize(token)
    assert scope == "station"
    return token, device


@pytest.fixture
def sensor(monkeypatch, tmp_path):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    cfg = {"inventory_backend": "native", "port": 443, "modules": {"server": True, "environment_monitoring": True}}
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    audits = []

    def capture(kind, subject, data=None, *, actor=None, **kwargs):
        if kind == "settings.changed":
            audits.append((actor, data, obs.bindings("workshop")))

    monkeypatch.setattr(event_sink, "emit", capture)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    token, device = _pair()
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    form = {"revision": 0, "location": "Cabinet", "model": "AHT20", "firmware": "1.2", "reference": "fixture",
            "calibrated_at": at.isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100,
            "humidity_offset_pct": 2, "battery_policy": "low", "battery_fresh_s": 600, "contact": "door"}
    initial = obs.enroll(device, "workshop", form, {device}, now=at)
    state = SimpleNamespace(device=device, paired_device_id=device, paired_device_scope="station")
    return SimpleNamespace(state=state, device=device, token=token, cfg=cfg, form=form, initial=initial, audits=audits)


def _hello(sensor, query=HELLO):
    return asyncio.run(routes.station_hello(SimpleNamespace(state=sensor.state, query_params=query)))


def _assert_transition(sensor):
    old, new = obs.bindings("workshop")
    assert old == sensor.initial
    assert new["effective_at"] > old["effective_at"]
    assert new == {**old, "revision": 2, "firmware": "1.3", "effective_at": new["effective_at"]}
    [(actor, data, persisted)] = sensor.audits
    assert persisted == [old, new]
    assert actor["type"] == "device" and actor["id"] == sensor.device
    assert all(value in data["changes"] for value in ("1.2", "1.3", "revision 2"))


@pytest.fixture
def report(sensor, tmp_path, monkeypatch):
    registry = telemetry.build_registry((telemetry.MetricSpec(obs.METRIC, "%", 0, 100),))
    path = tmp_path / "history.json"

    def history():
        return TelemetryHistory(registry, path=path)

    async def body(request, cap=None):
        return request.payload

    monkeypatch.setattr(routes, "_json", body)
    monkeypatch.setattr(routes, "get_ctx", lambda request: request.ctx)

    def send(kind="observation", fields=AIR, **changes):
        sample = {"sequence": 1, "epoch": sensor.initial["epoch"], "sample_age_s": 0, "firmware": "1.3",
                  **fields, **changes}
        ctx = SimpleNamespace(station_ingress=telemetry_ingress.StationIngress(history()))
        request = SimpleNamespace(state=sensor.state, ctx=ctx, payload={"environment_" + kind: sample})
        return asyncio.run(routes.station_telemetry(request))

    return send, history


@pytest.mark.parametrize("query", [HELLO, {"plain": "no openssl", "port": "5003", "version": "1.3"}])
def test_next_observation_without_setup_preserves_history(sensor, report, query):
    send, history = report
    assert json.loads(send(firmware="1.2").body) == {"accepted": 1}
    response = _hello(sensor, query)
    assert response.status_code == 200
    assert json.loads(response.body)["environment"] == {"epoch": sensor.initial["epoch"]}
    assert json.loads(send(sequence=2, quality="unverified").body) == {"accepted": 1}
    pairs = history().observations(obs.METRIC, "station:" + sensor.device)
    assert [(p["binding_revision"], p["sensor_firmware"], p["quality"]) for p in pairs] == [
        (1, "1.2", "valid"), (2, "1.3", "unverified")]
    _assert_transition(sensor)


def test_overlapping_hellos_follow_acceptance_order_and_allow_rollback(sensor, report, monkeypatch):
    entered, release = Event(), Event()
    voice = routes.voice_tab.hello_voice

    def pause_first_voice(cfg):
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=10)
        return voice(cfg)

    monkeypatch.setattr(routes.voice_tab, "hello_voice", pause_first_voice)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_hello, sensor)
        try:
            assert entered.wait(timeout=10)
            assert pairing.devices()[0]["version"] == "1.3"
            assert _hello(sensor, {**HELLO, "version": "1.4"}).status_code == 200
        finally:
            release.set()
        assert first.result(timeout=10).status_code == 200

    def check_versions(versions):
        rows = obs.bindings("workshop")
        assert [(row["revision"], row["firmware"]) for row in rows] == list(enumerate(versions, 1))
        assert pairing.devices()[0]["version"] == versions[-1]
        assert len(sensor.audits) == len(versions) - 1
        for revision, (_, data, persisted) in enumerate(sensor.audits, 2):
            assert persisted == rows[:revision]
            assert f"{versions[revision - 2]} -> {versions[revision - 1]}, revision {revision}" in data["changes"]

    send, _ = report
    check_versions(["1.2", "1.3", "1.4"])
    assert json.loads(send(firmware="1.4").body) == {"accepted": 1}

    # A fresh 1.3 hello after 1.4 is a legitimate rollback.
    assert _hello(sensor).status_code == 200
    check_versions(["1.2", "1.3", "1.4", "1.3"])
    assert json.loads(send(sequence=2, firmware="1.3").body) == {"accepted": 1}


def test_concurrent_hellos_retry_and_unchanged_save_are_idempotent(sensor):
    start = Barrier(2)

    def hello():
        start.wait(timeout=10)
        return _hello(sensor).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = [pool.submit(hello) for _ in range(2)]
        assert [task.result() for task in statuses] == [200, 200]
    assert _hello(sensor).status_code == 200
    for revision in (1, 2):
        with pytest.raises(obs.SessionConflict):
            obs.enroll(sensor.device, "workshop", {**sensor.form, "revision": revision}, {sensor.device})
    with pytest.raises(obs.SessionConflict):
        obs.enroll(sensor.device, "workshop", {**sensor.form, "revision": 2, "reenroll": True}, {sensor.device})
    current = {**sensor.form, "revision": 2, "firmware": "1.3"}
    assert obs.enroll(sensor.device, "workshop", current, {sensor.device})["revision"] == 2
    _assert_transition(sensor)


def test_write_failure_leaves_no_transition_and_retry_succeeds(sensor, monkeypatch):
    def fail(path, data):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(operational_state, "write", fail)
        with pytest.raises(OSError, match="disk full"):
            _hello(sensor)
    assert obs.bindings("workshop") == [sensor.initial]
    assert not sensor.audits
    assert _hello(sensor).status_code == 200
    _assert_transition(sensor)


@pytest.mark.parametrize(("kind", "fields"), [
    ("observation", AIR), ("battery", {"low": 0}), ("contact", {"transition": "opened"})])
def test_header_and_samples_cannot_rebind(sensor, report, kind, fields):
    assert pairing.authorize(sensor.token, "station/1.3") == (sensor.device, "station")
    assert pairing.devices()[0]["version"] == "1.3"
    assert _hello(sensor, {}).status_code == 200
    send, _ = report
    for epoch, code in (("other", "sensor_identity_changed"), (sensor.initial["epoch"], "firmware_changed")):
        response = send(kind, fields, epoch=epoch)
        assert response.status_code == 409 and json.loads(response.body)["error"] == code
    assert obs.bindings("workshop") == [sensor.initial]
    assert not sensor.audits


@pytest.mark.parametrize("case", ["missing", "malformed", "revoked", "foreign", "unpaired", "demo", "disabled"])
def test_only_successful_matching_hello_can_rebind(sensor, case, monkeypatch):
    query = HELLO.copy()
    if case == "missing":
        del query["version"]
    elif case == "malformed":
        query["version"] = "1.3\ninvalid"
    elif case == "revoked":
        assert pairing.revoke(sensor.device)
    elif case == "foreign":
        _, sensor.state.device = _pair()
    elif case == "unpaired":
        sensor.state.paired_device_scope = None
    elif case == "demo":
        monkeypatch.setattr(demo, "is_on", lambda: True)
    elif case == "disabled":
        sensor.cfg["modules"]["environment_monitoring"] = False
    response = _hello(sensor, query)
    if case in ("malformed", "revoked"):
        assert response.status_code == 400 and json.loads(response.body)["error"] == "bad_hello"
    monkeypatch.setattr(demo, "is_on", lambda: False)
    assert obs.bindings("workshop") == [sensor.initial]
    assert not sensor.audits


@pytest.mark.parametrize("version", ["1", "1.2.3.4", "v1.3", "1.3-dev", " 1.3 ", "1.３", "1." + "3" * 39])
def test_invalid_version_cannot_change_enrollment(sensor, version):
    _hello(sensor, {**HELLO, "version": version})
    assert obs.bindings("workshop") == [sensor.initial]
    assert not sensor.audits
