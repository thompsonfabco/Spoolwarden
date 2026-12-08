"""Stage 6 acceptance tests: telemetry ingest, read-only metering, energy attribution, rollups, maintenance, and API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import demo, modules
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import (
    analytics_api,
    analytics_rollup,
    energy_attribution,
    energy_meter,
    environment_corr,
    maintenance_schedule,
    sample_ingest,
    service,
)


def _make_req_app():
    from starlette.applications import Starlette
    from starlette.routing import Route

    routes = [
        Route("/api/production/v1/{path:path}", analytics_api.handle, methods=["GET", "POST", "HEAD"]),
    ]
    return Starlette(routes=routes)


# ---------------------------------------------------------------------------
# AT-098: Capability gating returns 404 not_found before any DB/network I/O
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("method", "path", "expected_cap"),
    [
        ("GET", "/api/production/v1/meters", "metering"),
        ("GET", "/api/production/v1/telemetry", "analytics"),
        ("GET", "/api/production/v1/reports", "analytics"),
        ("POST", "/api/production/v1/exports", "analytics"),
        ("GET", "/api/production/v1/maintenance", "maintenance_schedule"),
        ("GET", "/api/production/v1/environment-correlation", "environment"),
    ],
)
def test_at098_capability_disabled_returns_404_before_db(monkeypatch, method, path, expected_cap):
    seen_caps = []

    def _deny(cap, *, during_drain=False):
        seen_caps.append(cap)
        raise modules.ModuleError("print management capability is disabled")

    def _no_store(*_a, **_kw):
        raise AssertionError("store.get must not be called when capability is disabled")

    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(service, "require_capability", _deny)
    monkeypatch.setattr(store, "get", _no_store)

    client = TestClient(_make_req_app())
    resp = client.request(method, path)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not_found"}
    assert seen_caps == [expected_cap]


# ---------------------------------------------------------------------------
# AT-077 & AT-100: Bounded sample ingest, fan-out, demo refusal, loss counters
# ---------------------------------------------------------------------------
def test_at077_ingest_rejects_hostile_inputs_and_preserves_rich_ledger_on_scalar_failure(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    base = {
        "owner_id": "owner-1",
        "source_kind": "printer",
        "source_id": "printer-a",
        "provider": "klipper",
        "acquisition_id": "acq-1",
        "boot_epoch": "boot-1",
        "source_sequence": 1,
        "sequence_origin": "device",
        "observed_at_utc": now.isoformat(),
        "time_origin": "device",
        "quantity": "nozzle_temp_c",
        "unit": "C",
        "value": 215.5,
        "quality": "valid",
        "calibration_revision": "cal-1",
    }

    # Unauthorized source rejected
    with pytest.raises(sample_ingest.SampleIngestError, match="unauthorized"):
        sample_ingest.normalize_envelope(base, allowed_sources={"printer-b"}, now_utc=now)

    # Hostile client received_at_utc rejected
    hostile_rx = dict(base, received_at_utc=now.isoformat())
    with pytest.raises(sample_ingest.SampleIngestError, match="received_at_utc"):
        sample_ingest.normalize_envelope(hostile_rx, allowed_sources={"printer-a"}, now_utc=now)

    # Hostile future observed_at_utc rejected
    hostile_obs = dict(base, observed_at_utc=(now + timedelta(minutes=5)).isoformat())
    with pytest.raises(sample_ingest.SampleIngestError, match="future"):
        sample_ingest.normalize_envelope(hostile_obs, allowed_sources={"printer-a"}, now_utc=now)

    # Over-quota > MAX_READINGS (100) rejected
    with pytest.raises(sample_ingest.SampleIngestError, match="MAX_READINGS"):
        sample_ingest.fan_out_observation([base] * (sample_ingest.MAX_READINGS + 1), now_utc=now)

    # Single-acquisition fan-out: scalar TelemetryHistory failure never drops rich ledger
    captured_batches = []
    fake_tx = SimpleNamespace(
        cur=SimpleNamespace(
            execute=lambda _sql, params: captured_batches.append(params),
            fetchone=lambda: ({"outcome": "ok", "inserted": 1, "deduped": 0},),
        )
    )

    class _FailingHistory:
        def record_many(self, *_a, **_kw):
            raise RuntimeError("disk full")

    res = sample_ingest.fan_out_observation(
        [base],
        allowed_sources={"printer-a"},
        tx=fake_tx,
        scalar_history=_FailingHistory(),
        scalar_metric_map={"nozzle_temp_c": "printers.nozzle_temp"},
        now_utc=now,
    )
    assert res["outcome"] == "ok"
    assert res["inserted"] == 1
    assert res["scalar_failed"] is True
    assert len(captured_batches) == 1

    # Demo mode refuses ingest
    monkeypatch.setattr(demo, "is_on", lambda: True)
    with pytest.raises(sample_ingest.SampleIngestError, match="demo"):
        sample_ingest.normalize_envelope(base, now_utc=now)


def test_at100_bounded_queue_100_sources_tracks_drop_late_gap_and_prunes(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    q = sample_ingest.BoundedSampleQueue(max_per_source=2)

    for idx in range(100):
        src = f"src-{idx:03d}"
        env1 = sample_ingest.normalize_envelope(
            {
                "owner_id": "owner-1",
                "source_kind": "meter",
                "source_id": src,
                "provider": "fixture_ro",
                "acquisition_id": f"acq-{idx}-1",
                "boot_epoch": "b1",
                "source_sequence": 1,
                "sequence_origin": "device",
                "observed_at_utc": now.isoformat(),
                "time_origin": "device",
                "quantity": "power_w",
                "unit": "W",
                "power_w": 120.0,
                "quality": "valid",
                "calibration_revision": "c1",
            },
            now_utc=now,
        )
        q.push(env1)

    # Sequence gap + late arrival + queue overflow on src-000
    env_gap = sample_ingest.normalize_envelope(
        {
            "owner_id": "owner-1",
            "source_kind": "meter",
            "source_id": "src-000",
            "provider": "fixture_ro",
            "acquisition_id": "acq-000-4",
            "boot_epoch": "b1",
            "source_sequence": 4,
            "sequence_origin": "device",
            "observed_at_utc": (now - timedelta(seconds=10)).isoformat(),
            "time_origin": "device",
            "quantity": "power_w",
            "unit": "W",
            "power_w": 125.0,
            "quality": "valid",
            "calibration_revision": "c1",
        },
        now_utc=now,
    )
    q.push(env_gap)
    env_drop = sample_ingest.normalize_envelope(
        {
            "owner_id": "owner-1",
            "source_kind": "meter",
            "source_id": "src-000",
            "provider": "fixture_ro",
            "acquisition_id": "acq-000-5",
            "boot_epoch": "b1",
            "source_sequence": 5,
            "sequence_origin": "device",
            "observed_at_utc": (now + timedelta(seconds=5)).isoformat(),
            "time_origin": "device",
            "quantity": "power_w",
            "unit": "W",
            "power_w": 130.0,
            "quality": "valid",
            "calibration_revision": "c1",
        },
        now_utc=now,
    )
    q.push(env_drop)
    loss = q.loss_summary("src-000")
    assert loss["gap_count"] == 2
    assert loss["late_count"] == 1
    assert loss["dropped_count"] == 1

    fake_tx = SimpleNamespace(
        cur=SimpleNamespace(
            execute=lambda *_a: None,
            fetchone=lambda: ({"outcome": "ok", "pruned": 5},),
        )
    )
    pruned = sample_ingest.prune_expired_samples(now=now, tx=fake_tx)
    assert pruned == {"outcome": "ok", "pruned": 5}


# ---------------------------------------------------------------------------
# AT-079: Maintenance schedules, monotonic counters, observe_only vs manual_execution
# ---------------------------------------------------------------------------
def test_at079_maintenance_monotonic_and_profile_lock_gating(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    assert maintenance_schedule.compute_monotonic_delta(None, 10) == Decimal("10")
    assert maintenance_schedule.compute_monotonic_delta(10, 15) == Decimal("5")
    # Counter reset never produces negative service hours
    assert maintenance_schedule.compute_monotonic_delta(15, 3) == Decimal("3")

    calls = []
    fake_tx = SimpleNamespace(
        cur=SimpleNamespace(
            execute=lambda _sql, params: calls.append(params),
            fetchone=lambda: ({"outcome": "ok", "due_created": 1, "locked": 0},),
        )
    )

    # observe_only -> enforce_locks=False
    monkeypatch.setattr(service, "status", lambda: {"state": "ENABLED/DISARMED", "capabilities": ["core", "maintenance_schedule"]})
    maintenance_schedule.service_schedules_tick(tx=fake_tx)
    assert calls[-1][1] is False

    # manual_execution -> enforce_locks=True
    monkeypatch.setattr(
        service,
        "status",
        lambda: {"state": "ENABLED/DISARMED", "capabilities": ["core", "manual_execution", "maintenance_schedule"]},
    )
    maintenance_schedule.service_schedules_tick(tx=fake_tx)
    assert calls[-1][1] is True

    # Static redacted health check label
    assert maintenance_schedule.MAINTENANCE_HEALTH_CHECK.label == "Print management maintenance scheduler"
    assert maintenance_schedule.maintenance_due_health() is True


# ---------------------------------------------------------------------------
# AT-022: ReadOnlyMeterPort, endpoint allowlist, demo refusal, rollover vs reset
# ---------------------------------------------------------------------------
def test_at022_read_only_meter_and_reset_vs_rollover(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)

    with pytest.raises(energy_meter.MeterSecurityError):
        energy_meter.validate_endpoint_ref("shelly_ro", "http://192.168.1.50/rpc")
    with pytest.raises(energy_meter.MeterSecurityError):
        energy_meter.validate_endpoint_ref("local_pdu_ro", "pdu-1/outlet/0")

    class _BadSwitchPort:
        def read_meter(self, endpoint_ref):
            return None

        def set_relay(self, on):
            return on

    with pytest.raises(energy_meter.MeterSecurityError):
        energy_meter.assert_read_only_port(_BadSwitchPort())

    # Rollover vs unconfirmed reset
    assert energy_meter.classify_counter_transition(Decimal("65500"), Decimal("20"), width_bits=16) == (
        "rollover",
        Decimal("56"),
    )
    assert energy_meter.classify_counter_transition(Decimal("500"), Decimal("20"), width_bits=16) == (
        "reset_break",
        None,
    )


# ---------------------------------------------------------------------------
# AT-024: Decimal intervals, counter_delta > trapezoid, reset/gap breaks, DST fold
# ---------------------------------------------------------------------------
def test_at024_interval_attribution_and_dst_fold_splitting():
    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    samples = [
        {"observed_at_utc": t0, "counter_wh": "100.000000", "power_w": "500.0"},
        {"observed_at_utc": t0 + timedelta(seconds=15), "counter_wh": "102.500000", "power_w": "500.0"},
        # Counter reset -> reset_break
        {"observed_at_utc": t0 + timedelta(seconds=30), "counter_wh": "1.000000", "power_w": "500.0"},
        # Long gap > 3 * 15s (45s) without counters -> unknown_gap
        {"observed_at_utc": t0 + timedelta(seconds=120), "counter_wh": None, "power_w": "200.0"},
        {"observed_at_utc": t0 + timedelta(seconds=135), "counter_wh": None, "power_w": "400.0"},
    ]
    segs = energy_attribution.compute_interval_energy(samples, nominal_interval_s=15)
    assert segs[0].method == "counter_delta"
    assert segs[0].source_total_wh == Decimal("2.500000")
    assert segs[1].method == "reset_break"
    assert segs[1].source_total_wh is None
    assert segs[2].method == "unknown_gap"
    assert segs[2].source_total_wh is None
    assert segs[3].method == "trapezoid_power"
    # (200 + 400)/2 * 15 / 3600 = 1.25 Wh
    assert segs[3].source_total_wh == Decimal("1.250000")

    # DST fall-back in America/New_York on 2026-11-01 05:00Z (01:00 EDT fold=0) -> 07:00Z (02:00 EST)
    dst_splits = energy_attribution.split_interval_at_boundaries(
        datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc),
        "America/New_York",
    )
    assert len(dst_splits) == 2
    assert dst_splits[0]["dst_fold"] == 0
    assert dst_splits[1]["dst_fold"] == 1


# ---------------------------------------------------------------------------
# AT-023: Conservation invariant & parent/child non-double-counting
# ---------------------------------------------------------------------------
def test_at023_conservation_and_parent_child_rollup():
    allocs = energy_attribution.allocate_interval_energy(
        Decimal("100"),
        [
            {"attempt_id": "a1", "printer_id": "p1", "bucket": "printing", "attribution_kind": "measured_direct", "energy_wh": "35"},
            {"attempt_id": "a2", "printer_id": "p2", "bucket": "printing", "attribution_kind": "modeled", "energy_wh": "45"},
        ],
    )
    summary = energy_attribution.summarize_conservation(Decimal("100"), allocs)
    assert summary["conserved"] is True
    assert summary["measured_direct_wh"] == Decimal("35.000000")
    assert summary["modeled_wh"] == Decimal("45.000000")
    assert summary["unattributed_wh"] == Decimal("20.000000")
    assert summary["source_total_wh"] == Decimal("100.000000")

    rollup = energy_attribution.rollup_meter_hierarchy(
        [
            {"meter_id": "parent", "parent_meter_id": None, "source_total_wh": "100"},
            {"meter_id": "child-1", "parent_meter_id": "parent", "source_total_wh": "35"},
            {"meter_id": "child-2", "parent_meter_id": "parent", "source_total_wh": "45"},
        ]
    )
    assert rollup["total_wh"] == Decimal("100.000000")
    assert rollup["children_wh"] == Decimal("80.000000")
    assert rollup["parent_residual_wh"] == Decimal("20.000000")


# ---------------------------------------------------------------------------
# AT-025, AT-078, AT-095: Rollups, missing prices, public isolation, 30-day expiry
# ---------------------------------------------------------------------------
def test_at025_at078_at095_rollups_and_retention():
    p_start = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    p_end = datetime(2026, 5, 2, 0, 0, tzinfo=timezone.utc)

    # AT-025: zero accepted units -> N/A, missing price -> incomplete/None (never 0)
    r_missing = analytics_rollup.compute_report_rollup(
        owner_id="owner-1",
        project_key="",
        scope={"site": "main"},
        report_kind="daily",
        period_start=p_start,
        period_end=p_end,
        iana_timezone="UTC",
        attempts=[{"state": "completed", "active_s": 100}],
        inspections=[{"accepted": 0, "rejected": 1}],
        usage_inputs=[{"attempt_id": "a1", "grams": "10.0", "accepted": False}],
        cost_snapshots={},
        now=p_end + timedelta(days=2),
    )
    assert r_missing["status"] == "provisional"
    assert r_missing["metrics"]["cost_status"] == "incomplete"
    assert r_missing["metrics"]["material_cost"] is None
    assert r_missing["metrics"]["cost_per_good_unit"] == "N/A"

    # AT-078: public monthly metric leaks zero private IDs or costs
    pub = analytics_rollup.public_monthly_metric([r_missing], ("2026-05", "2026-06"))
    assert pub == {"2026-05": 0.0, "2026-06": None}

    # AT-095: > 30-day raw expiry
    prior = {
        "rollup_id": "11111111-1111-1111-1111-111111111111",
        "version": 1,
        "status": "final",
        "currency": "USD",
        "coverage": {"energy_coverage_pct": "100.00"},
        "metrics": {"accepted_units": 5},
    }
    unavail = analytics_rollup.compute_report_rollup(
        owner_id="owner-1",
        project_key="",
        scope={"site": "main"},
        report_kind="daily",
        period_start=p_start,
        period_end=p_end,
        iana_timezone="UTC",
        attempts=[],
        inspections=[],
        usage_inputs=[],
        cost_snapshots={},
        now=p_end + timedelta(days=35),
        raw_available=False,
        requested_raw_dependent_correction=True,
        prior_rollup=prior,
        reviewer_id="rev-1",
        correction_reason="raw_recompute",
    )
    assert unavail["status"] == "calculation_unavailable"
    assert unavail["evidence_horizon_ok"] is False
    assert unavail["prior_version_preserved"] == 1


# ---------------------------------------------------------------------------
# PM-606 & PM-607: Exports, redacted report_contributor, alert_type, environment
# ---------------------------------------------------------------------------
def test_pm606_pm607_exports_redaction_and_environment_correlation(monkeypatch):
    csv_text = analytics_api._format_export_csv(
        [
            {
                "rollup_id": "r1",
                "report_kind": "daily",
                "period_start": "2026-05-01T00:00:00Z",
                "period_end": "2026-05-02T00:00:00Z",
                "iana_timezone": "America/New_York",
                "status": "final",
                "version": 1,
                "calc_version": "stage6-rollup-v1",
                "currency": "USD",
                "coverage": {"energy_coverage_pct": "98.50"},
                "metrics": {"accepted_units": 4, "cost_per_good_unit": "1.25", "measured_energy_wh": "50.0", "modeled_energy_wh": "0"},
            }
        ]
    )
    header = csv_text.splitlines()[0]
    for col in ("units", "currency", "coverage", "metric_version", "period_zone", "status"):
        assert col in header

    monkeypatch.setattr(
        service,
        "status",
        lambda: {"state": "ENABLED/DISARMED", "profile": "full_production", "capabilities": ["core", "analytics"]},
    )
    lines = analytics_api.report_contributor({}, None)
    assert any("state=ENABLED/DISARMED" in line for line in lines)
    assert analytics_api.alert_type.key == "extension.print_management.maintenance_due"

    # PM-607: missing sensors stay unavailable; aligned sensors tagged advisory_non_causal
    unavail = environment_corr.correlate_environment(attempts=[], observations=[], allowed_sources={"env-1"})
    assert unavail["status"] == "unavailable"
    assert unavail["provenance"] == "advisory_non_causal"
    assert unavail["causal_claim"] is False


def test_stage6_quality_propagation_15min_dst_and_poll_overflow(monkeypatch):
    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    stale_segs = energy_attribution.compute_interval_energy(
        [
            {"observed_at_utc": t0, "counter_wh": "10.0", "quality": "valid"},
            {"observed_at_utc": t0 + timedelta(seconds=15), "counter_wh": "12.0", "quality": "stale"},
            {"observed_at_utc": t0 + timedelta(seconds=30), "power_w": "300.0", "quality": "suspect"},
            {"observed_at_utc": t0 + timedelta(seconds=45), "power_w": "300.0", "quality": "valid"},
        ],
        nominal_interval_s=15,
    )
    assert stale_segs[0].quality == "stale"
    assert stale_segs[0].allow_job_attribution is False
    assert stale_segs[1].quality == "unavailable"
    assert stale_segs[1].allow_job_attribution is False
    assert stale_segs[2].quality == "suspect"
    assert stale_segs[2].allow_job_attribution is False

    # S6-B7: compute_interval_energy emits source_total_wh=None, quality="unavailable", allow_job_attribution=False
    unavail_segs = energy_attribution.compute_interval_energy(
        [
            {"observed_at_utc": t0, "counter_wh": "10.0", "power_w": "200.0", "quality": "valid"},
            {"observed_at_utc": t0 + timedelta(seconds=15), "counter_wh": "12.0", "power_w": "250.0", "quality": "unavailable"},
        ],
        nominal_interval_s=15,
    )
    assert len(unavail_segs) == 1
    assert unavail_segs[0].source_total_wh is None
    assert unavail_segs[0].quality == "unavailable"
    assert unavail_segs[0].allow_job_attribution is False

    # Half-hour offset zone: America/St_Johns DST fall-back 2026-11-01 03:30Z -> 05:30Z
    st_johns = energy_attribution.split_interval_at_boundaries(
        datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc),
        "America/St_Johns",
    )
    assert [s["dst_fold"] for s in st_johns] == [0, 1]

    # Australia/Lord_Howe 30-min DST transition (2026-04-04 14:30Z -> 16:30Z)
    lord_howe = energy_attribution.split_interval_at_boundaries(
        datetime(2026, 4, 4, 14, 30, tzinfo=timezone.utc),
        datetime(2026, 4, 4, 16, 30, tzinfo=timezone.utc),
        "Australia/Lord_Howe",
    )
    assert len(lord_howe) >= 2
    assert any(s["dst_fold"] == 1 for s in lord_howe)

    # poll_meters surfaces overflow when envelopes exceed MAX_READINGS
    monkeypatch.setattr(demo, "is_on", lambda: False)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    class _DualPort:
        def read_meter(self, endpoint_ref):
            return energy_meter.MeterReading(
                meter_id=endpoint_ref,
                owner_id="owner-1",
                observed_at_utc=now,
                unit="Wh",
                calibration_revision="cal-1",
                boot_epoch="boot-1",
                source_sequence=1,
                acquisition_id=f"acq-{endpoint_ref}",
                counter_wh=Decimal("100"),
                power_w=Decimal("250"),
            )

    endpoints = [("fixture_ro", f"m-{idx}") for idx in range(60)]
    with pytest.raises(ValueError, match="MAX_READINGS"):
        energy_meter.poll_meters(_DualPort(), endpoints, now_utc=now)

    # S6-B7: normalize_reading_values preserves "unavailable" and "suspect" over "stale" clock drift
    drifted_obs = now - timedelta(hours=2)
    for preserved_quality in ("unavailable", "suspect"):
        drifted = energy_meter.MeterReading(
            meter_id="m-drift",
            owner_id="owner-1",
            observed_at_utc=drifted_obs,
            unit="Wh",
            calibration_revision="cal-1",
            boot_epoch="boot-1",
            source_sequence=1,
            acquisition_id=f"acq-{preserved_quality}",
            counter_wh=Decimal("10"),
            power_w=Decimal("100"),
            quality=preserved_quality,
        )
        _, _, norm_q = energy_meter.normalize_reading_values(drifted, now_utc=now)
        assert norm_q == preserved_quality

    drifted_valid = energy_meter.MeterReading(
        meter_id="m-drift",
        owner_id="owner-1",
        observed_at_utc=drifted_obs,
        unit="Wh",
        calibration_revision="cal-1",
        boot_epoch="boot-1",
        source_sequence=2,
        acquisition_id="acq-valid-drift",
        counter_wh=Decimal("10"),
        power_w=Decimal("100"),
        quality="valid",
    )
    _, _, norm_valid_q = energy_meter.normalize_reading_values(drifted_valid, now_utc=now)
    assert norm_valid_q == "stale"


def test_stage6_rollup_source_total_wh_and_export_unavailable(monkeypatch):
    p_start = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
    p_end = datetime(2026, 5, 2, 0, 0, tzinfo=timezone.utc)
    rollup = analytics_rollup.compute_report_rollup(
        owner_id="owner-1",
        project_key="",
        scope={"site": "main"},
        report_kind="daily",
        period_start=p_start,
        period_end=p_end,
        iana_timezone="UTC",
        attempts=[{"state": "completed", "active_s": 60}],
        inspections=[{"accepted": 2, "rejected": 0}],
        usage_inputs=[{"attempt_id": "a1", "grams": "5.0", "accepted": True}],
        cost_snapshots={},
        energy_allocations=[
            {"attribution_kind": "measured_direct", "energy_wh": "30.000000"},
            {"attribution_kind": "unattributed", "energy_wh": "10.000000"},
        ],
        now=p_end + timedelta(days=1),
    )
    assert rollup["metrics"]["source_total_wh"] == "40.000000"
    assert rollup["metrics"]["cost_per_good_unit"] is None

    csv_text = analytics_api._format_export_csv([rollup])
    assert "unavailable" in csv_text.splitlines()[1]
    json_payload = analytics_api._format_export_json([rollup])
    assert json_payload["rows"][0]["metrics"]["cost_per_good_unit"] == "unavailable"


def test_stage6_api_routes_auth_and_export_download(monkeypatch):
    from uuid import uuid4

    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(analytics_api, "_proof", lambda _req: (b"tok", "user-1"))

    class _Tx:
        pass

    class _CtxMgr:
        def __enter__(self):
            return (_Tx(), SimpleNamespace(user_id="user-1"))

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        store,
        "get",
        lambda _name=None: SimpleNamespace(
            read=SimpleNamespace(user=lambda *_a, **_kw: _CtxMgr()),
            write=SimpleNamespace(user=lambda *_a, **_kw: _CtxMgr()),
        ),
    )

    exp_id = uuid4()
    monkeypatch.setattr(
        analytics_api.production_analytics,
        "get_export",
        lambda _tx, eid: {"outcome": "ok", "export": {"export_id": str(eid), "expired": False}},
    )
    monkeypatch.setattr(
        analytics_api.production_analytics,
        "list_maintenance",
        lambda _tx, printer=None: {"outcome": "ok", "schedules": []},
    )
    monkeypatch.setattr(
        analytics_api.production_analytics,
        "query_telemetry",
        lambda *_a, **_kw: {"outcome": "denied"},
    )

    client = TestClient(_make_req_app())
    dl = client.get(f"/api/production/v1/exports/{exp_id}/download")
    assert dl.status_code == 200
    assert dl.json()["export"]["export_id"] == str(exp_id)

    sched = client.get("/api/production/v1/maintenance/schedules")
    assert sched.status_code == 200

    env_denied = client.get("/api/production/v1/environment-correlation")
    assert env_denied.status_code == 403

    # S6-B8: POST /api/production/v1/meters bind payload missing target_id returns 422 (not 500)
    bad_bind = client.post(
        "/api/production/v1/meters",
        json={
            "meter_id": str(uuid4()),
            "target_kind": "printer",
            "effective_from": "2026-06-01T00:00:00Z",
            "site_evidence": "photo-1",
        },
    )
    assert bad_bind.status_code == 422


def test_0030_stage6_postgres_invariants(pg_role_conn):
    from types import SimpleNamespace
    from uuid import uuid4

    import psycopg
    from test_enterprise_pg_ctx_catalog_grants import _seed_policy, _seed_role, _seed_session, _seed_user

    from spoolwarden.enterprise.store.repos import production_analytics

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur)
        perms = {
            "production.meters__view": 1,
            "production.meters__manage": 2,
            "production.maintenance__manage": 2,
            "production.analytics__view": 2,
            "production.analytics__export": 2,
        }
        _seed_role(cur, "s6-op", perms)
        u1 = _seed_user(cur, "s6-user-1", "s6-op")
        u2 = _seed_user(cur, "s6-user-2", "s6-op")
        tok1 = _seed_session(cur, u1)
        tok2 = _seed_session(cur, u2)
        cur.execute(
            "INSERT INTO production.printer_profile (printer_id, owner_id, registry_generation, revision) "
            "VALUES ('p-s6-1', %s, 1, 1)",
            (u1,),
        )

    writer = pg_role_conn("sw_service_w", autocommit=True)
    reader = pg_role_conn("sw_service_r", autocommit=True)

    # 1. Register meter for u1
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        reg = production_analytics.register_meter(
            SimpleNamespace(cur=cur),
            owner_id=u1,
            project_key="",
            pool_id=None,
            parent_meter_id=None,
            name="s6-meter-1",
            protocol="fixture_ro",
            endpoint_ref="fixture/m1",
            unit="Wh",
            counter_width_bits=32,
            calibration_revision="cal-1",
            accuracy_envelope_pct=1.0,
            read_only_verified=True,
            enabled=True,
        )
        assert reg["outcome"] == "created"
        meter_id = reg["meter_id"]

    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)

    # 2a. Conserving interval commit succeeds
    iv_id = str(uuid4())
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        res = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": iv_id,
                    "owner_id": u1,
                    "project_key": "",
                    "meter_id": meter_id,
                    "start_utc": t0.isoformat(),
                    "end_utc": t1.isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "50.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [
                {
                    "interval_id": iv_id,
                    "owner_id": u1,
                    "project_key": "",
                    "bucket": "printing",
                    "attribution_kind": "measured_direct",
                    "energy_wh": "50.000000",
                    "calc_version": "stage6-energy-v1",
                }
            ],
        )
        assert res == {"outcome": "ok", "intervals": 1, "allocations": 1}

    # 2b. Conservation violation rejected
    bad_iv = str(uuid4())
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="conservation"):
        with writer.transaction(), writer.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
            production_analytics.commit_energy_intervals(
                SimpleNamespace(cur=cur),
                [
                    {
                        "interval_id": bad_iv,
                        "owner_id": u1,
                        "project_key": "",
                        "meter_id": meter_id,
                        "start_utc": t1.isoformat(),
                        "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                        "local_zone": "UTC",
                        "dst_fold": 0,
                        "method": "counter_delta",
                        "source_total_wh": "50.000000",
                        "known_seconds": "3600.000",
                        "gap_seconds": "0.000",
                        "quality": "valid",
                        "calibration_revision": "cal-1",
                        "calc_version": "stage6-energy-v1",
                    }
                ],
                [
                    {
                        "interval_id": bad_iv,
                        "owner_id": u1,
                        "project_key": "",
                        "bucket": "printing",
                        "attribution_kind": "measured_direct",
                        "energy_wh": "40.000000",
                        "calc_version": "stage6-energy-v1",
                    }
                ],
            )

    # 2c. Cross-owner allocation rejected
    cross_iv = str(uuid4())
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        cross_res = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": cross_iv,
                    "owner_id": u1,
                    "project_key": "",
                    "meter_id": meter_id,
                    "start_utc": t1.isoformat(),
                    "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "10.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [
                {
                    "interval_id": cross_iv,
                    "owner_id": u2,
                    "project_key": "",
                    "bucket": "printing",
                    "attribution_kind": "measured_direct",
                    "energy_wh": "10.000000",
                    "calc_version": "stage6-energy-v1",
                }
            ],
        )
        assert cross_res["outcome"] == "denied"

    # 2d. Overlap trigger rejects overlapping interval on same meter/zone
    ov_iv = str(uuid4())
    with pytest.raises(psycopg.Error):
        with writer.transaction(), writer.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
            production_analytics.commit_energy_intervals(
                SimpleNamespace(cur=cur),
                [
                    {
                        "interval_id": ov_iv,
                        "owner_id": u1,
                        "project_key": "",
                        "meter_id": meter_id,
                        "start_utc": (t0 + timedelta(minutes=30)).isoformat(),
                        "end_utc": (t1 + timedelta(minutes=30)).isoformat(),
                        "local_zone": "UTC",
                        "dst_fold": 0,
                        "method": "counter_delta",
                        "source_total_wh": "10.000000",
                        "known_seconds": "3600.000",
                        "gap_seconds": "0.000",
                        "quality": "valid",
                        "calibration_revision": "cal-1",
                        "calc_version": "stage6-energy-v1",
                    }
                ],
                [
                    {
                        "interval_id": ov_iv,
                        "owner_id": u1,
                        "project_key": "",
                        "bucket": "printing",
                        "attribution_kind": "measured_direct",
                        "energy_wh": "10.000000",
                        "calc_version": "stage6-energy-v1",
                    }
                ],
            )

    # 3. Maintenance counter advance scope check & monotonic advance
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok2,))
        denied_cnt = production_analytics.advance_maintenance_counter(
            SimpleNamespace(cur=cur),
            printer_id="p-s6-1",
            counter_kind="hours",
            raw_reading=Decimal("10.0"),
            source="klipper",
        )
        assert denied_cnt["outcome"] == "denied"

    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        ok_cnt = production_analytics.advance_maintenance_counter(
            SimpleNamespace(cur=cur),
            printer_id="p-s6-1",
            counter_kind="hours",
            raw_reading=Decimal("10.0"),
            source="klipper",
        )
        assert ok_cnt["outcome"] == "ok"
        assert Decimal(str(ok_cnt["total_value"])) == Decimal("10.000")

    # 4. Report publish with calculation_unavailable
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        rep = production_analytics.publish_report(
            SimpleNamespace(cur=cur),
            owner_id=u1,
            project_key="",
            scope_digest=analytics_rollup.compute_scope_digest({"site": "main"}),
            report_kind="daily",
            period_start=t0,
            period_end=t1,
            iana_timezone="UTC",
            currency=None,
            status="calculation_unavailable",
            predecessor_id=None,
            calc_version="stage6-rollup-v1",
            coverage={"raw_available": False},
            metrics={},
            evidence_horizon_ok=False,
            unavailable_reasons=["raw_telemetry_expired"],
            provisional_until=t1 + timedelta(days=7),
        )
        assert rep["outcome"] == "ok"
        assert rep["version"] == 1

    # 5. Export create + ctx.production_export_get
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        exp = production_analytics.create_export(
            SimpleNamespace(cur=cur),
            owner_id=u1,
            project_key="",
            report_kind="daily",
            format="csv",
            filters={},
            row_count=1,
            byte_size=128,
            metric_version="stage6-rollup-v1",
        )
        assert exp["outcome"] == "created"
        export_id = exp["export_id"]

    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        got = production_analytics.get_export(SimpleNamespace(cur=cur), export_id)
        assert got["outcome"] == "ok"
        assert str(got["export"]["export_id"]) == str(export_id)

    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok2,))
        foreign = production_analytics.get_export(SimpleNamespace(cur=cur), export_id)
        assert foreign["outcome"] == "not_found"

    # 6. S6-B1: unprivileged / empty context & cross-tenant denied on commit_energy_intervals and publish_report
    with writer.transaction(), writer.cursor() as cur:
        empty_commit = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": str(uuid4()),
                    "owner_id": u1,
                    "project_key": "",
                    "meter_id": meter_id,
                    "start_utc": t1.isoformat(),
                    "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "10.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [
                {
                    "interval_id": str(uuid4()),
                    "owner_id": u1,
                    "project_key": "",
                    "bucket": "printing",
                    "attribution_kind": "measured_direct",
                    "energy_wh": "10.000000",
                    "calc_version": "stage6-energy-v1",
                }
            ],
        )
        assert empty_commit == {"outcome": "denied"}

        empty_rep = production_analytics.publish_report(
            SimpleNamespace(cur=cur),
            owner_id=u1,
            project_key="",
            scope_digest=analytics_rollup.compute_scope_digest({"site": "main"}),
            report_kind="daily",
            period_start=t0,
            period_end=t1,
            iana_timezone="UTC",
            currency=None,
            status="calculation_unavailable",
            predecessor_id=None,
            calc_version="stage6-rollup-v1",
            coverage={"raw_available": False},
            metrics={},
            evidence_horizon_ok=False,
            unavailable_reasons=["raw_telemetry_expired"],
            provisional_until=t1 + timedelta(days=7),
        )
        assert empty_rep == {"outcome": "denied"}

    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok2,))
        tok2_commit_u1 = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": str(uuid4()),
                    "owner_id": u1,
                    "project_key": "",
                    "meter_id": meter_id,
                    "start_utc": t1.isoformat(),
                    "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "10.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [],
        )
        assert tok2_commit_u1 == {"outcome": "denied"}

        tok2_rep_u1 = production_analytics.publish_report(
            SimpleNamespace(cur=cur),
            owner_id=u1,
            project_key="",
            scope_digest=analytics_rollup.compute_scope_digest({"site": "main"}),
            report_kind="daily",
            period_start=t0,
            period_end=t1,
            iana_timezone="UTC",
            currency=None,
            status="calculation_unavailable",
            predecessor_id=None,
            calc_version="stage6-rollup-v1",
            coverage={"raw_available": False},
            metrics={},
            evidence_horizon_ok=False,
            unavailable_reasons=["raw_telemetry_expired"],
            provisional_until=t1 + timedelta(days=7),
        )
        assert tok2_rep_u1 == {"outcome": "denied"}

    # 7. S6-B3 & NB-2: cross-tenant meter_id / correction_of denied and never hides u1's interval
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok2,))
        reg_u2 = production_analytics.register_meter(
            SimpleNamespace(cur=cur),
            owner_id=u2,
            project_key="",
            pool_id=None,
            parent_meter_id=None,
            name="s6-meter-2",
            protocol="fixture_ro",
            endpoint_ref="fixture/m2",
            unit="Wh",
            counter_width_bits=32,
            calibration_revision="cal-1",
            accuracy_envelope_pct=1.0,
            read_only_verified=True,
            enabled=True,
        )
        assert reg_u2["outcome"] == "created"
        meter_u2 = reg_u2["meter_id"]

        cross_meter_iv = str(uuid4())
        denied_meter = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": cross_meter_iv,
                    "owner_id": u2,
                    "project_key": "",
                    "meter_id": meter_id,
                    "start_utc": t1.isoformat(),
                    "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "10.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [
                {
                    "interval_id": cross_meter_iv,
                    "owner_id": u2,
                    "project_key": "",
                    "bucket": "printing",
                    "attribution_kind": "measured_direct",
                    "energy_wh": "10.000000",
                    "calc_version": "stage6-energy-v1",
                }
            ],
        )
        assert denied_meter == {"outcome": "denied"}

        cross_corr_iv = str(uuid4())
        denied_corr = production_analytics.commit_energy_intervals(
            SimpleNamespace(cur=cur),
            [
                {
                    "interval_id": cross_corr_iv,
                    "owner_id": u2,
                    "project_key": "",
                    "meter_id": meter_u2,
                    "correction_of": iv_id,
                    "start_utc": t1.isoformat(),
                    "end_utc": (t1 + timedelta(hours=1)).isoformat(),
                    "local_zone": "UTC",
                    "dst_fold": 0,
                    "method": "counter_delta",
                    "source_total_wh": "10.000000",
                    "known_seconds": "3600.000",
                    "gap_seconds": "0.000",
                    "quality": "valid",
                    "calibration_revision": "cal-1",
                    "calc_version": "stage6-energy-v1",
                }
            ],
            [
                {
                    "interval_id": cross_corr_iv,
                    "owner_id": u2,
                    "project_key": "",
                    "bucket": "printing",
                    "attribution_kind": "measured_direct",
                    "energy_wh": "10.000000",
                    "calc_version": "stage6-energy-v1",
                }
            ],
        )
        assert denied_corr == {"outcome": "denied"}

    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        u1_ivs = production_analytics.query_energy_intervals(SimpleNamespace(cur=cur), meter_id=meter_id)
        assert u1_ivs["outcome"] == "ok"
        assert any(str(row["interval_id"]) == iv_id for row in u1_ivs["intervals"])

    # 8. S6-B4 & S6-B5: overridden maintenance_due not re-locked on next tick; out-of-scope complete/override denied
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        sched_res = production_analytics.upsert_maintenance_schedule(
            SimpleNamespace(cur=cur),
            printer_id="p-s6-1",
            name="nozzle-check",
            trigger_kind="hours",
            interval_value=Decimal("5.0"),
            checklist_schema={"items": ["inspect_nozzle"]},
            enforce_lock=True,
            active=True,
        )
        assert sched_res["outcome"] in ("created", "ok")

    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_maintenance_tick')")
        eval1 = production_analytics.evaluate_maintenance(SimpleNamespace(cur=cur), now=t1, enforce_locks=True)
        assert eval1["outcome"] == "ok"
        assert eval1["due_created"] >= 1
        assert eval1["locked"] >= 1

    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        mlist = production_analytics.list_maintenance(SimpleNamespace(cur=cur), printer="p-s6-1")
        assert mlist["outcome"] == "ok"
        due_id = mlist["schedules"][0]["active_due"]["due_id"]

    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        ov_res = production_analytics.override_maintenance(
            SimpleNamespace(cur=cur),
            due_id=due_id,
            reason="urgent print",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=4),
        )
        assert ov_res["outcome"] == "ok"
        assert ov_res["state"] == "overridden"

    with owner.transaction(), owner.cursor() as cur:
        cur.execute("UPDATE production.printer_guard SET maintenance_locked = false WHERE printer_id = 'p-s6-1'")

    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_maintenance_tick')")
        eval2 = production_analytics.evaluate_maintenance(SimpleNamespace(cur=cur), now=t1 + timedelta(minutes=5), enforce_locks=True)
        assert eval2["outcome"] == "ok"
        assert eval2["locked"] == 0

    with owner.transaction(), owner.cursor() as cur:
        cur.execute("SELECT maintenance_locked FROM production.printer_guard WHERE printer_id = 'p-s6-1'")
        assert cur.fetchone()[0] is False

    # Out-of-scope / unprivileged complete & override return denied
    with writer.transaction(), writer.cursor() as cur:
        denied_comp = production_analytics.complete_maintenance(
            SimpleNamespace(cur=cur),
            due_id=due_id,
            checklist_result={"inspect_nozzle": True},
        )
        assert denied_comp == {"outcome": "denied"}
        denied_ov = production_analytics.override_maintenance(
            SimpleNamespace(cur=cur),
            due_id=due_id,
            reason="unauthorized",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        assert denied_ov == {"outcome": "denied"}

    # 9. S6-B9: ctx.production_telemetry_query returns an attempts list
    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (tok1,))
        telem = production_analytics.query_telemetry(SimpleNamespace(cur=cur))
        assert telem["outcome"] == "ok"
        assert isinstance(telem["attempts"], list)
