"""Qualified observation fixtures; live sensor/radio calibration remains a separate gate."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from spoolwarden import config, telemetry, telemetry_ingress
from spoolwarden.plugins.environment_monitoring import observations as obs
from spoolwarden.telemetry_history import TelemetryHistory


@pytest.fixture
def sensor(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "native", "spoolman_url": "http://127.0.0.1:7913", "modules": {"server": True, "environment_monitoring": True}})
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    form = {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": (at - timedelta(days=1)).isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100}
    binding = obs.enroll("station1", "workshop", form, {"station1"}, now=at)
    sample = {"sequence": 17, "epoch": binding["epoch"], "quality": "valid", "temperature_c": 20, "humidity_pct": 50,
              "sample_age_s": 4, "firmware": "1.2"}
    registry = telemetry.build_registry((telemetry.MetricSpec(obs.METRIC, "%", 0, 100),))
    return binding, form, sample, registry


def test_pair_and_quality_derive_only_from_a_single_current_observation(sensor):
    binding, _, sample, _ = sensor
    now = datetime.now(timezone.utc).timestamp()
    good = obs.normalize(binding, sample, received=now)
    assert good["dewpoint_c"] == pytest.approx(9.3, abs=.1)
    assert good["absolute_humidity_g_m3"] == pytest.approx(8.6, abs=.1)
    for delta in ({"quality": "heated"}, {"quality": "recovering"}, {"quality": "clipped"}, {"quality": "unverified"},
                  {"sample_age_s": 61}, {"humidity_pct": 0}, {"humidity_pct": 100}):
        result = obs.normalize(binding, {**sample, **delta}, received=now)
        assert result["dewpoint_c"] is None and result["absolute_humidity_g_m3"] is None
        assert result["raw_humidity_pct"] == delta.get("humidity_pct", 50)
    for delta in ({"source": "station:else"}, {"humidity_pct": float("nan")}, {"temperature_c": None}, {"epoch": "wrong"}):
        with pytest.raises(ValueError):
            obs.normalize(binding, {**sample, **delta}, received=now)


def test_scoped_revision_dedup_after_prune_restart_and_eviction(sensor, tmp_path):
    binding, form, sample, registry = sensor
    history = TelemetryHistory(registry, path=tmp_path / "test.json", capacity=3)
    ingress = telemetry_ingress.StationIngress(history)
    assert ingress.record("station1", {"environment_observation": sample}) == 1
    sample2 = {**sample, "sequence": 18, "humidity_pct": 98}
    updated = obs.enroll("station1", "workshop", {**form, "revision": 1, "humidity_offset_pct": 4}, {"station1"},
                         now=datetime.now(timezone.utc) - timedelta(minutes=2))
    assert updated["epoch"] == binding["epoch"]
    assert obs.ingest("station1", sample2, history) == 1
    pairs = history.observations(obs.METRIC, "station:station1")
    assert [(v["calibration_revision"], v["quality"]) for v in pairs] == [(1, "valid"), (2, "outside_calibration")]
    assert pairs[1]["raw_humidity_pct"] == 98 and pairs[1]["humidity_pct"] is None
    # Legacy scalar writers can evict a pair without losing the sequence cursor.
    history.record_many([(obs.METRIC, "station:other", 50)] * 3)
    history.prune()
    reopened = TelemetryHistory(registry, path=tmp_path / "test.json", capacity=3)
    assert not reopened.observations(obs.METRIC, "station:station1")
    assert obs.ingest("station1", sample2, reopened) == 0
    assert obs.ingest("station1", sample, reopened) == 0
    assert obs.bindings("someone_else") == []
    with pytest.raises(telemetry_ingress.IngressDenied):
        obs.ingest("station2", sample, reopened)


def test_legacy_panel_cannot_assert_quality_or_refresh_repeated_measurements(monkeypatch):
    import threading
    import time
    from spoolwarden.station import air
    state = SimpleNamespace(lock=threading.Lock(), state={})
    monkeypatch.setattr(air, "st", state)
    air.on_air(b"AIR 20 50 -")
    first = air.observation("epoch")
    second = air.observation("epoch")
    assert first["sequence"] == second["sequence"] and second["sample_age_s"] >= first["sample_age_s"]
    assert first["quality"] == "unverified"
    state.state["air_seen_monotonic"] = time.monotonic() - 65
    assert air.observation("epoch") is None


@pytest.mark.parametrize(("nodes", "metrics", "expected_daily_rows", "expected_seconds"), [
    (50, 2, 28800, 30000), (100, 1, 28800, 30000), (100, 2, 57600, 15000)])
def test_fixture_retained_raw_windows(nodes, metrics, expected_daily_rows, expected_seconds, monkeypatch, tmp_path, sensor):
    from spoolwarden import telemetry_history
    clock = [1_800_000_000]
    monkeypatch.setattr(telemetry_history, "time", SimpleNamespace(time=lambda: clock[0]))
    keys = ["fixture.humidity", "fixture.temperature"][:metrics]
    registry = telemetry.build_registry(tuple(telemetry.MetricSpec(k, "C") for k in keys))
    h = TelemetryHistory(registry, path=tmp_path / "measured.json")
    cycle = [(key, "station:" + str(i), 25) for i in range(nodes) for key in keys]
    assert len(cycle) * 86400 // 300 == expected_daily_rows
    for _ in range(10000 // len(cycle) + 1):
        clock[0] += 300
        h.record_many(cycle)
    samples = h.read(keys[0], source="station:0", limit=10000)
    assert samples[-1].at - samples[0].at + 300 == expected_seconds
    assert expected_daily_rows * 30 > h.capacity


def test_aggregate_keeps_quality_counts_across_raw_eviction_and_restart(sensor, tmp_path):
    binding, _, sample, registry = sensor
    path = tmp_path / "compact.json"
    history = TelemetryHistory(registry, path=path, capacity=1)
    assert obs.ingest("station1", sample, history) == 1
    assert obs.ingest("station1", {**sample, "sequence": 18, "quality": "heated"}, history) == 1
    history.prune()
    reopened = TelemetryHistory(registry, path=path, capacity=1)
    rows = reopened.daily_observations(obs.METRIC, "station:station1")
    assert sum(row["samples"] for row in rows) == 2
    assert sum(row["valid"] for row in rows) == 1
    assert [row["minimum"] for row in rows if row["valid"]] == [50]
    assert not reopened.daily_observations(obs.METRIC, "station:unrelated")


def test_selected_source_frame_preserves_conversion_and_binary_power_evidence():
    from spoolwarden.plugins.environment_monitoring.source_fixture import decode_battery, decode_sht40
    # Sensirion's BE EF example has CRC 92. Zero and full-scale words have CRC 81 and AC.
    for frame, raw, display in (("beef92000081", -6, 0), ("beef92ffffac", 119, 100)):
        value = decode_sht40(bytes.fromhex(frame), "off")
        assert (value["quality"], value["raw_humidity_pct"], value["display_humidity_pct"]) == ("boundary_uncertain", raw, display)
    for damaged, expected in (("beef93ffffac", (False, True)), ("beef92ffffad", (True, False))):
        corrupt = decode_sht40(bytes.fromhex(damaged))
        assert corrupt["quality"] == "crc_error" and corrupt["raw_humidity_pct"] is None
        assert (corrupt["temperature_crc_ok"], corrupt["humidity_crc_ok"]) == expected
    assert decode_battery(bytes.fromhex("1500")) == "no_low_warning"
    assert decode_battery(bytes.fromhex("1501")) == "reported_low"
    for invalid in ("15", "1502", "150100", "0101"):
        with pytest.raises(ValueError):
            decode_battery(bytes.fromhex(invalid))


def test_explicitly_bound_local_switch_uses_its_own_delivery_cursor(sensor, tmp_path):
    from spoolwarden.plugins.environment_monitoring import contact
    from spoolwarden.plugins.environment_monitoring.metrics import CONTACT
    binding, form, _, _ = sensor
    pair = {"epoch": binding["epoch"], "firmware": binding["firmware"], "sequence": 3,
            "sample_age_s": 0, "transition": "closed"}
    registry = telemetry.build_registry((telemetry.MetricSpec(CONTACT, "flag", 0, 1),))
    history = TelemetryHistory(registry, path=tmp_path/"contacts.json")
    with pytest.raises(telemetry_ingress.IngressDenied):
        contact.ingest("station1", pair, history)
    obs.enroll("station1", "workshop", {**form, "revision": 1, "contact": "fixture switch"}, {"station1"})
    assert contact.ingest("station1", pair, history) == 1
    assert contact.ingest("station1", pair, history) == 0
    assert history.observations(CONTACT, "contact:station1")[0]["location"] == binding["location"]
    with pytest.raises(ValueError):
        contact.ingest("station1", {**pair, "source": "different-station"}, history)
    with pytest.raises(ValueError):
        contact.ingest("station1", {**pair, "sample_age_s": 99}, history)


def test_versioned_exposure_and_excursions_survive_eviction(sensor, tmp_path, monkeypatch):
    import time
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.plugins.environment_monitoring import policies, projection
    from test_environment_projection import policy
    binding, _, sample, registry = sensor
    start = int(time.time()) - 600
    path = tmp_path / "projection.json"
    history = TelemetryHistory(registry, path=path, capacity=2)
    source = "station:station1"
    settings = policies.path_for("workshop", authority_id(config.load()))
    form = {**policy(), "revision": 0, "action": "threshold", "source": "local calibration",
            "min_temp_c": 19, "max_temp_c": 21}
    policies.change(settings, form, now=datetime.fromtimestamp(start, timezone.utc))
    expected_rows = []
    for idx, (offset, humidity) in enumerate(((60, 70), (120, 70), (180, 70), (240, 35), (540, 70), (600, 35))):
        if offset == 180:
            policies.change(settings, {**form, "revision": 1, "warn_rh": 80, "min_temp_c": 21, "max_temp_c": 25}, now=datetime.fromtimestamp(start+offset, timezone.utc))
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: start + offset)
            assert obs.ingest("station1", {**sample, "sequence": idx, "humidity_pct": humidity, "sample_age_s": 0}, history)
            expected_rows.append(history.observations(obs.METRIC, source, limit=1)[0])
    thresholds = policies.status(settings)["thresholds"]
    assert [r["policy_revision"] for r in expected_rows] == [1, 1, 2, 2, 2, 2]
    expected = projection.evaluate(expected_rows, thresholds, "PLA", "", start, start+600)
    assert expected["policy_revisions"] == [1, 2] and expected["above_seconds"] == 120 and expected["unknown_seconds"] == 360
    assert expected["band_unknown_seconds"] == 360
    assert [(b["revision"], b["temp_band"], b["rh_band"], b["seconds"]) for b in expected["band_exposure"]] == [
        (1, "middle", "high", 120), (2, "low", "middle", 120)]
    reopened = TelemetryHistory(registry, path=path, capacity=2)
    reopened.prune()
    assert len(reopened.scoped_observations(obs.METRIC, {source})) == 2
    restored = reopened.projection_evidence(obs.METRIC, {source}, start, start+600)
    assert projection.evaluate(restored, thresholds, "PLA", "", start, start+600) == expected
    assert not reopened.projection_evidence(obs.METRIC, {"station:unrelated"}, start, start+600)
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: start + 32 * 86400)
        reopened.prune()
        assert not list(tmp_path.glob("projection.json.projection-*"))
