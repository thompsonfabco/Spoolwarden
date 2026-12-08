"""Stage 4 unit and integration tests for assignment rules, engine, reconciliation, and pools."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden.enterprise.store.repos import production_assignment, production_gateway_status
from spoolwarden.plugins.print_management import (
    assignment_api,
    assignment_engine,
    assignment_reconcile,
    assignment_rules,
    gateway_status,
    pool_endpoints,
    rules_api,
)
from spoolwarden.rules import Intent


def _make_at017_snapshot():
    return {
        "event_epoch": str(uuid4()),
        "admission_open": True,
        "recovery_hold": False,
        "required_nozzle_mm": "0.4",
        "inventory_authority": {
            "authority_id": "spoolman-main",
            "backend": "spoolman",
            "generation": 1,
            "verified": True,
        },
        "plate": {
            "plate_id": str(uuid4()),
            "job_id": str(uuid4()),
            "artifact_id": str(uuid4()),
            "owner_id": "owner-1",
            "project_key": "proj-1",
            "source_index": 0,
            "revision": 1,
            "state": "queued",
        },
        "job": {
            "job_id": str(uuid4()),
            "destination": "hub",
            "recovery_held": False,
            "preflight_valid": True,
            "request_payload": {
                "plates": [
                    {
                        "plate_index": 0,
                        "material_channels": [
                            {
                                "channel": 0,
                                "material": "PETG",
                                "color_hex": "000000",
                                "estimated_print_g": 120,
                                "estimated_purge_g": 15,
                            }
                        ],
                    }
                ]
            },
        },
        "spools": [
            {
                "authority_id": "spoolman-main",
                "spool_id": "101",
                "registration_marker": "mk-101",
                "stock": {"lower_g": "180.000", "material": "PETG", "color_hex": "000000"},
                "outstanding_g": "20.000",
                "uncertain_count": 0,
            },
            {
                "authority_id": "spoolman-main",
                "spool_id": "102",
                "registration_marker": "mk-102",
                "stock": {"lower_g": "145.000", "material": "PETG", "color_hex": "000000"},
                "outstanding_g": "0.000",
                "uncertain_count": 0,
            },
        ],
        "printers": [
            {
                "printer_id": "printer-a",
                "config_digest": "cfg-a",
                "nozzle_mm": "0.4",
                "bed_confirmed": False,
                "slot_verified": True,
                "mapped_spool_ids": ["101"],
                "qualification": {"configuration_digest": "cfg-a"},
                "guard": {
                    "maintenance_locked": False,
                    "unsettled_claim": False,
                    "ready_report": True,
                    "ready_snapshot": True,
                    "ready_enrollment": True,
                },
                "circuit": {"static_admissible": True},
                "factors": {
                    "material_loaded": "1",
                    "predicted_finish": "100",
                    "fewer_changes": "0",
                    "lower_waste": "5",
                    "energy_cost": "10",
                    "balanced_utilization": "30",
                    "qualification_preference": "1",
                },
            },
            {
                "printer_id": "printer-b",
                "config_digest": "cfg-b",
                "nozzle_mm": "0.4",
                "bed_confirmed": True,
                "slot_verified": True,
                "mapped_spool_ids": ["102"],
                "qualification": {"configuration_digest": "cfg-b"},
                "guard": {
                    "maintenance_locked": False,
                    "unsettled_claim": False,
                    "ready_report": True,
                    "ready_snapshot": True,
                    "ready_enrollment": True,
                },
                "circuit": {"static_admissible": True},
            },
            {
                "printer_id": "printer-c",
                "config_digest": "cfg-c",
                "nozzle_mm": "0.6",
                "bed_confirmed": True,
                "slot_verified": True,
                "mapped_spool_ids": ["101"],
                "qualification": {"configuration_digest": "cfg-c"},
                "guard": {
                    "maintenance_locked": False,
                    "unsettled_claim": False,
                    "ready_report": True,
                    "ready_snapshot": True,
                    "ready_enrollment": True,
                },
                "circuit": {"static_admissible": True},
            },
        ],
    }


def test_at075_rule_validation_and_recompute_dedupe(monkeypatch):
    valid = assignment_rules.validate_rule_set({
        "schema_version": 1,
        "mode": "shadow",
        "scope": {"owner_id": "owner-1"},
        "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": True}],
        "weights": {"material_loaded": 50, "predicted_finish": 50},
        "minimum_mass_buffer_percent": 10,
        "minimum_mass_buffer_g": 10,
    })
    assert len(valid.definition_digest) == 64
    assert valid.mode == "shadow"

    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({"schema_version": True})
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({"schema_version": 1, "eval": "1+1"})
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({"schema_version": 1, "minimum_mass_buffer_percent": 5})
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({"schema_version": 1, "minimum_mass_buffer_g": 9})
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({
            "schema_version": 1,
            "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": False}],
        })
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({
            "schema_version": 1,
            "hard_filters": [{"field": "qualified_profile", "op": "ne", "value": True}],
        })
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({
            "schema_version": 1,
            "hard_filters": [{"field": f"f{i}", "op": "eq", "value": i} for i in range(17)],
        })
    with pytest.raises(ValueError):
        assignment_rules.validate_rule_set({
            "schema_version": 1,
            "weights": {f"w{i}": 1 for i in range(17)},
        })

    epoch = str(uuid4())
    proj_id = str(uuid4())
    seen_ids = set()

    class _Tx:
        pass

    class _Ctx:
        def __enter__(self):
            return _Tx()

        def __exit__(self, *args):
            return False

    fake_store = SimpleNamespace(write=SimpleNamespace(task=lambda _name: _Ctx()))
    monkeypatch.setattr(assignment_rules.service, "require_capability", lambda *_a, **_k: {})
    monkeypatch.setattr(assignment_rules.store, "get", lambda *_a: fake_store)
    monkeypatch.setattr(
        production_assignment,
        "recompute_policy_snapshot",
        lambda _tx, **_k: {
            "outcome": "ok",
            "event_epoch": epoch,
            "rules": [
                {
                    "status": "published",
                    "event_epoch": epoch,
                    "definition_digest": valid.definition_digest,
                }
            ],
        },
    )

    def _fake_advance(_tx, cursor_name, event_epoch, last_seq, digest, projection_id):
        if projection_id in seen_ids:
            return {"outcome": "duplicate", "cursor_name": cursor_name}
        seen_ids.add(projection_id)
        return {"outcome": "ok", "cursor_name": cursor_name, "event_epoch": event_epoch, "last_stream_sequence": last_seq}

    monkeypatch.setattr(production_assignment, "outbox_advance", _fake_advance)
    intent = Intent("r1", "print_management.request_recompute", (("scope", "owner-1"),), 42)
    first = assignment_rules.execute_request_recompute(
        intent,
        projection_id=proj_id,
        expected_epoch=epoch,
        expected_digest=valid.definition_digest,
    )
    assert first["outcome"] == "ok"
    dup = assignment_rules.execute_request_recompute(
        intent,
        projection_id=proj_id,
        expected_epoch=epoch,
        expected_digest=valid.definition_digest,
    )
    assert dup["outcome"] == "duplicate"
    stale = assignment_rules.execute_request_recompute(
        intent,
        projection_id=str(uuid4()),
        expected_epoch=str(uuid4()),
        expected_digest=valid.definition_digest,
    )
    assert stale["outcome"] == "stale_epoch"


def test_at017_deterministic_evaluation_and_replay():
    snap = _make_at017_snapshot()
    decision = assignment_engine.evaluate(snap)
    assert decision.required_mass_g == Decimal("148.500")
    assert decision.recommended_printer_id == "printer-a"

    by_id = {c["printer_id"]: c for c in decision.candidates}
    assert by_id["printer-a"]["classification"] == "eligible"
    assert Decimal(by_id["printer-a"]["score"]) == Decimal("1.0")
    assert by_id["printer-a"]["start_allowed"] is False
    assert by_id["printer-a"]["start_hold"] == "bed_not_confirmed"

    assert by_id["printer-b"]["classification"] == "rejected"
    assert by_id["printer-b"]["reason"] == "material_shortage"
    assert by_id["printer-b"]["shortfall_g"] == "3.500"

    assert by_id["printer-c"]["classification"] == "rejected"
    assert by_id["printer-c"]["reason"] == "nozzle_mismatch"

    # Replay reproduces identical output
    record = {
        "input_snapshot": snap,
        "candidates": list(decision.candidates),
        "excluded_factors": list(decision.excluded_factors),
        "active_weight_sum": str(decision.active_weight_sum),
        "recommended_printer_id": decision.recommended_printer_id,
    }
    assignment_engine.replay(record)
    with pytest.raises(AssertionError):
        assignment_engine.replay({**record, "recommended_printer_id": "printer-b"})

    # Uniform missing-data exclusion + deterministic printer_id tie-break
    snap2 = _make_at017_snapshot()
    snap2["printers"] = [
        {**snap2["printers"][0], "printer_id": "printer-z", "bed_confirmed": True},
        {
            **snap2["printers"][0],
            "printer_id": "printer-a",
            "bed_confirmed": True,
            "factors": {
                "material_loaded": "1",
                "predicted_finish": "100",
                "fewer_changes": "0",
                "lower_waste": "5",
                # energy_cost intentionally omitted
                "balanced_utilization": "30",
                "qualification_preference": "1",
            },
        },
    ]
    d2 = assignment_engine.evaluate(snap2)
    assert "energy_cost" in d2.excluded_factors
    assert d2.recommended_printer_id == "printer-a"


def test_pm402_provisional_and_multi_spool_allocation():
    snap = _make_at017_snapshot()
    snap["printers"] = [{**snap["printers"][0], "slot_verified": False, "load_plan_id": "lp-1"}]
    decision = assignment_engine.evaluate(snap)
    assert decision.recommended_printer_id is None
    assert decision.candidates[0]["classification"] == "provisional"
    assert decision.candidates[0]["start_allowed"] is False
    assert decision.candidates[0]["reason"] == "provisional_load_plan"

    plan = assignment_reconcile.plan_multi_spool(
        [{"channel": 0, "material": "PETG", "color_hex": "000000", "estimated_print_g": 120, "estimated_purge_g": 15}],
        [
            {
                "authority_id": "auth-1",
                "spool_id": "20",
                "registration_marker": "m20",
                "lower_g": "90.000",
                "outstanding_g": "0.000",
                "material": "PETG",
                "color_hex": "000000",
                "uncertain_count": 0,
            },
            {
                "authority_id": "auth-1",
                "spool_id": "10",
                "registration_marker": "m10",
                "lower_g": "80.000",
                "outstanding_g": "0.000",
                "material": "PETG",
                "color_hex": "000000",
                "uncertain_count": 0,
            },
        ],
        authority_id="auth-1",
    )
    assert plan["outcome"] == "ok"
    assert [k["spool_id"] for k in plan["guard_keys"]] == ["10", "20"]
    total = sum(Decimal(a["grams"]) for a in plan["allocations"])
    assert total == Decimal("148.500")


def test_at018_live_moonraker_and_bambu_terminal_reconciliation(monkeypatch):
    calls = []

    def _fake_reconcile(_tx, attempt_id, authority_id, generation, spool_id, marker, confirmed_g, observed_lower_g, rev):
        calls.append((attempt_id, authority_id, generation, spool_id, marker, confirmed_g, observed_lower_g, rev))
        # 180 - (20 + 148.5) = 11.5; after 40g verified deduction: 140 - (20 + 108.5) = 11.5
        outstanding = Decimal("20.000") + (Decimal("148.500") - confirmed_g)
        return {
            "outcome": "ok",
            "applied_g": str(confirmed_g),
            "outstanding_g": str(outstanding),
            "free_g": str(observed_lower_g - outstanding),
        }

    monkeypatch.setattr(production_assignment, "reconcile_live_deduction", _fake_reconcile)
    res = assignment_reconcile.reconcile_live_usage(
        object(),
        attempt_id=str(uuid4()),
        authority_id="spoolman-main",
        generation=1,
        spool_id="101",
        marker="mk-101",
        confirmed_g=Decimal("40.000"),
        observed_lower_g=Decimal("140.000"),
        source_revision="rev-40",
    )
    assert res["outcome"] == "ok"
    assert Decimal(res["free_g"]) == Decimal("11.500")
    assert len(calls) == 1

    monkeypatch.setattr(
        production_assignment,
        "reconcile_terminal_usage",
        lambda _tx, attempt_id, _auth, _gen, _spool, _marker: {
            "outcome": "ok",
            "consumed_count": 1,
            "attempt_id": attempt_id,
        },
    )
    settled = assignment_reconcile.reconcile_terminal_usage(
        object(),
        attempt_id=str(uuid4()),
        authority_id="spoolman-main",
        generation=1,
        spool_id="101",
        marker="mk-101",
    )
    assert settled["outcome"] == "ok" and settled["consumed_count"] == 1


def test_at041_pool_status_and_cursor_reset(monkeypatch):
    broker = gateway_status.StatusBroker(now=lambda: 1000.0)
    pool_ep = str(uuid4())
    phys_ep = str(uuid4())
    epoch = str(uuid4())
    pool_binding = production_gateway_status.Binding(
        endpoint=pool_ep,
        revision=3,
        source=None,
        generation=None,
        epoch=epoch,
        scope=("admin", 1),
        enrollment=None,
        reason="pooled_endpoint",
    )
    phys_binding = production_gateway_status.Binding(
        endpoint=phys_ep,
        revision=7,
        source="printer-a",
        generation=2,
        epoch=epoch,
        scope=("admin", 1),
        enrollment=5,
        reason=None,
    )

    monkeypatch.setattr(gateway_status, "_assignment_enabled", lambda: True)
    pool_data_queued = {
        "endpoint_id": pool_ep,
        "endpoint_revision": 3,
        "pool_id": "pool-petg",
        "allowed_profile_ids": ["voron-04"],
        "member_count": 2,
        "queued_count": 1,
        "assigned_count": 0,
        "assigned_jobs": [],
    }
    queued_snap = broker.snapshot(pool_binding, pool_data=pool_data_queued)
    assert queued_snap["endpoint_kind"] == "pool"
    assert queued_snap["pool_state"] == "queued"
    assert queued_snap["printer_state"] is None
    assert queued_snap["temperatures_c"] == {"nozzle": None, "bed": None, "chamber": None}
    assert queued_snap["null_reasons"]["printer_state"] == "unassigned_pool"

    obs = SimpleNamespace(
        generation=2,
        session="s1",
        revision=10,
        connectivity="online",
        execution="printing",
        reported_at=995.0,
        sampled_at=995.0,
        percent=42,
        slot_presence=(True, False),
        slots_reported=True,
        remaining_min=15,
        layer=10,
        total_layers=50,
        temperatures=(240.0, 80.0, 45.0),
    )
    broker.publish("printer-a", epoch, "klipper", 5, obs)
    pool_data_assigned = {
        **pool_data_queued,
        "queued_count": 0,
        "assigned_count": 1,
        "assigned_jobs": [
            {
                "plate_id": "pl-1",
                "attempt_id": "att-1",
                "assigned_endpoint_id": phys_ep,
                "assigned_endpoint_revision": 7,
            }
        ],
    }
    assigned_snap = broker.snapshot(pool_binding, pool_data=pool_data_assigned, physical_binding=phys_binding)
    assert assigned_snap["pool_state"] == "assigned"
    assert assigned_snap["printer_state"] == "printing"
    assert assigned_snap["assigned_printer_endpoint_id"] == phys_ep
    assert assigned_snap["temperatures_c"]["nozzle"] == 240.0

    secret = b"test-secret-32-bytes-long-000000"
    cursor = pool_endpoints.pool_cursor_token(
        secret,
        endpoint_id=pool_ep,
        endpoint_revision=3,
        event_epoch=epoch,
        pool_data=pool_data_assigned,
    )
    pool_endpoints.validate_pool_cursor(
        cursor,
        secret,
        endpoint_id=pool_ep,
        endpoint_revision=3,
        event_epoch=epoch,
        pool_data=pool_data_assigned,
    )
    # Reassignment invalidates cursor
    reassigned = {
        **pool_data_assigned,
        "assigned_jobs": [
            {
                "plate_id": "pl-1",
                "attempt_id": "att-2",
                "assigned_endpoint_id": str(uuid4()),
                "assigned_endpoint_revision": 8,
            }
        ],
    }
    with pytest.raises(pool_endpoints.PoolCursorResetRequired):
        pool_endpoints.validate_pool_cursor(
            cursor,
            secret,
            endpoint_id=pool_ep,
            endpoint_revision=3,
            event_epoch=epoch,
            pool_data=reassigned,
        )


def test_pm405_shadow_override_cannot_bypass_hard_filter(monkeypatch):
    recorded = []
    monkeypatch.setattr(assignment_api, "_assignment_enabled", lambda: True)
    monkeypatch.setattr(assignment_api.service, "require_capability", lambda *_a, **_k: {})
    monkeypatch.setattr(assignment_api, "_record_shadow_override", lambda *args: recorded.append(args))

    from spoolwarden.plugins.print_management import reservations

    monkeypatch.setattr(reservations, "assign", lambda *_a, **_k: {"outcome": "held", "reason_code": "material_shortage"})

    req = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path="/api/production/v1/plates/00000000-0000-0000-0000-000000000001/assign"),
        query_params={},
        path_params={"id": "00000000-0000-0000-0000-000000000001"},
    )
    body = {
        "attempt_id": str(uuid4()),
        "revision": 1,
        "printer_id": "printer-b",
        "qualification_id": str(uuid4()),
        "approval_id": str(uuid4()),
        "override_reason": "prefer printer-b",
    }
    resp = assignment_api._run(req, (b"tok", "user-1"), body)
    assert resp.status_code == 409
    assert json.loads(resp.body) == {"error": "held", "reason_code": "material_shortage"}
    assert recorded == []


def test_at098_stage4_routes_return_404_when_disabled(monkeypatch):
    monkeypatch.setattr(assignment_api, "_assignment_enabled", lambda: False)
    monkeypatch.setattr(rules_api, "_assignment_enabled", lambda: False)
    monkeypatch.setattr(gateway_status, "_assignment_enabled", lambda: False)

    req_cand = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path="/api/production/v1/plates/00000000-0000-0000-0000-000000000001/candidates"),
        query_params={},
        path_params={"id": "00000000-0000-0000-0000-000000000001"},
    )
    res_cand = assignment_api._run(req_cand, (b"tok", "user-1"), {})
    assert res_cand.status_code == 404
    assert json.loads(res_cand.body) == {"error": "not_found"}

    for method, path in (
        ("GET", "/api/production/v1/rules"),
        ("POST", "/api/production/v1/rules"),
        ("POST", "/api/production/v1/rules/00000000-0000-0000-0000-000000000001/simulate"),
        ("POST", "/api/production/v1/rules/00000000-0000-0000-0000-000000000001/publish"),
    ):
        req = SimpleNamespace(
            method=method,
            url=SimpleNamespace(path=path),
            query_params={},
            path_params={"id": "00000000-0000-0000-0000-000000000001"},
        )
        res = rules_api._run(req, (b"tok", "user-1"), {})
        assert res.status_code == 404
        assert json.loads(res.body) == {"error": "not_found"}


def test_engine_floor_rounding_unknown_facts_and_channel_aggregation():
    snap = _make_at017_snapshot()
    # Unknown preflight_valid (None) must be rejected.
    snap_bad_pf = {**snap, "job": {**snap["job"], "preflight_valid": None}}
    d_pf = assignment_engine.evaluate(snap_bad_pf)
    assert all("job_ineligible" in c["failed_gates"] for c in d_pf.candidates)

    # Ready report > 15s old must be rejected as state_stale.
    snap_stale = _make_at017_snapshot()
    snap_stale["printers"][0]["guard"] = {**snap_stale["printers"][0]["guard"], "ready_report_age_s": 16.5}
    d_stale = assignment_engine.evaluate(snap_stale)
    by_id = {c["printer_id"]: c for c in d_stale.candidates}
    assert "state_stale" in by_id["printer-a"]["failed_gates"]

    # Missing slot_verified (without load_reviews) must be rejected.
    snap_noslot = _make_at017_snapshot()
    del snap_noslot["printers"][0]["slot_verified"]
    d_noslot = assignment_engine.evaluate(snap_noslot)
    by_id2 = {c["printer_id"]: c for c in d_noslot.candidates}
    assert by_id2["printer-a"]["classification"] == "rejected"

    # ROUND_FLOOR on free_g (180.0009 - 20.000 = 160.0009 -> 160.000, not 160.001).
    snap_floor = _make_at017_snapshot()
    snap_floor["spools"][0]["stock"]["lower_g"] = "180.0009"
    d_floor = assignment_engine.evaluate(snap_floor)
    by_floor = {c["printer_id"]: c for c in d_floor.candidates}
    assert by_floor["printer-a"]["free_g"] == "160.000"

    # Mandatory invariant in hard_filters evaluates against computed gate flags.
    rule = {
        "schema_version": 1,
        "mode": "recommend",
        "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": True}],
    }
    d_rule = assignment_engine.evaluate(snap, rule)
    assert d_rule.recommended_printer_id == "printer-a"

    # Multi-channel shared spool aggregation with per-channel max(1.10x, +10g) buffer.
    snap_multi = _make_at017_snapshot()
    snap_multi["job"]["request_payload"]["plates"][0]["material_channels"] = [
        {"channel": 0, "material": "PETG", "color_hex": "000000", "estimated_print_g": 20, "estimated_purge_g": 0},
        {"channel": 1, "material": "PETG", "color_hex": "000000", "estimated_print_g": 20, "estimated_purge_g": 0},
    ]
    # Each channel needs max(22, 30) = 30g -> 60g total. Spool 101 has 160g free, so eligible.
    del snap_multi["printers"][0]["slot_verified"]
    snap_multi["printers"][0]["load_reviews"] = [
        {
            "channel": 0,
            "spool_id": "101",
            "material": "PETG",
            "color_hex": "000000",
            "registration_marker": "mk-101",
            "lower_g": "180.000",
            "outstanding_g": "20.000",
            "uncertain_count": 0,
            "authority_id": "spoolman-main",
            "authority_generation": 1,
        },
        {
            "channel": 1,
            "spool_id": "101",
            "material": "PETG",
            "color_hex": "000000",
            "registration_marker": "mk-101",
            "lower_g": "180.000",
            "outstanding_g": "20.000",
            "uncertain_count": 0,
            "authority_id": "spoolman-main",
            "authority_generation": 1,
        },
    ]
    d_multi = assignment_engine.evaluate(snap_multi)
    by_multi = {c["printer_id"]: c for c in d_multi.candidates}
    assert by_multi["printer-a"]["classification"] == "eligible"
    assert d_multi.required_mass_g == Decimal("60.000")


def test_reconcile_tick_flags_uncertain_on_authority_mismatch(monkeypatch):
    flagged = []

    class _Tx:
        pass

    class _Ctx:
        def __enter__(self):
            return _Tx()

        def __exit__(self, *args):
            return False

    fake_store = SimpleNamespace(write=SimpleNamespace(task=lambda _name: _Ctx()))
    monkeypatch.setattr(assignment_reconcile.demo, "is_on", lambda: False)
    monkeypatch.setattr(assignment_reconcile.service, "require_capability", lambda *_a, **_k: {})
    monkeypatch.setattr(assignment_reconcile.store, "get", lambda *_a: fake_store)
    monkeypatch.setattr(assignment_reconcile, "_fetch_inventory_snapshot", lambda _cfg: ("other-authority", {}))
    monkeypatch.setattr(assignment_reconcile, "expire_prestart_reservations", lambda _tx: {"outcome": "ok"})
    monkeypatch.setattr(
        production_assignment,
        "active_held_reservations",
        lambda _tx, limit=50: {
            "outcome": "ok",
            "items": [
                {
                    "reservation_id": str(uuid4()),
                    "attempt_id": str(uuid4()),
                    "authority_id": "spoolman-main",
                    "authority_generation": 1,
                    "spool_id": "101",
                    "registration_marker": "mk-101",
                }
            ],
        },
    )
    monkeypatch.setattr(
        assignment_reconcile,
        "reconcile_live_usage",
        lambda _tx, **kw: flagged.append(kw) or {"outcome": "uncertain"},
    )
    assignment_reconcile.reconcile_tick()
    assert len(flagged) == 1
    assert flagged[0]["confirmed_g"] is None
    assert flagged[0]["authority_id"] == "spoolman-main"


def test_pool_cursor_hashes_all_sorted_assigned_jobs():
    secret = b"test-secret-32-bytes-long-000000"
    pool_ep = str(uuid4())
    epoch = str(uuid4())
    j1 = {"plate_id": "p1", "attempt_id": "a1", "assigned_endpoint_id": str(uuid4()), "assigned_endpoint_revision": 1}
    j2 = {"plate_id": "p2", "attempt_id": "a2", "assigned_endpoint_id": str(uuid4()), "assigned_endpoint_revision": 1}
    j2_changed = {**j2, "attempt_id": "a2-new"}
    c1 = pool_endpoints.pool_cursor_token(
        secret, endpoint_id=pool_ep, endpoint_revision=1, event_epoch=epoch, pool_data={"assigned_jobs": [j1, j2]}
    )
    # Order-insensitive for same jobs, sensitive to second job mutation.
    pool_endpoints.validate_pool_cursor(
        c1, secret, endpoint_id=pool_ep, endpoint_revision=1, event_epoch=epoch, pool_data={"assigned_jobs": [j2, j1]}
    )
    with pytest.raises(pool_endpoints.PoolCursorResetRequired):
        pool_endpoints.validate_pool_cursor(
            c1, secret, endpoint_id=pool_ep, endpoint_revision=1, event_epoch=epoch, pool_data={"assigned_jobs": [j1, j2_changed]}
        )


def _setup_pg_app(pg_role_conn, tmp_path, monkeypatch, *, profile="full_production", role="operator"):
    from spoolwarden import config
    from spoolwarden.api import create_app
    from test_print_management_ownership import _login

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, tok = _login(cur, f"s4-{uuid4().hex[:8]}", role)
    root = tmp_path / f"state-{uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FK_STATE", str(root))
    config.save({
        **NATIVE,
        "modules": {"server": True, "enterprise": True, "print_management": True},
        "print_management": {"profile": profile},
    })
    return owner, uid, tok, create_app(sm=object(), printers=object())


def test_pg_at075_publish_simulate_and_recompute(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from spoolwarden import config
    from spoolwarden.enterprise.store.repos import production_reservations
    from spoolwarden.plugins.print_management import reservations
    from test_enterprise_pg_reservations import _ready_assignment

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch, role="administrator")
    plate, _body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch)
    with pg_store["service"].write.user(hashlib.sha256(tok.encode()).digest(), expected_user_id=uid) as (tx, _):
        plan = production_reservations.plan(
            tx, plate, _body["printer_id"], _body["qualification_id"], _body["approval_id"], _body["attempt_id"], 1
        )
    assert plan["outcome"] == "ok", plan
    assert reservations.refresh(plan, config.load(), pg_store["service"].write) is not None
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app) as client:
        create = client.post(
            "/api/production/v1/rules",
            headers=headers,
            json={
                "name": "stage4-shadow",
                "mode": "shadow",
                "owner_id": str(uid),
                "definition": {
                    "schema_version": 1,
                    "mode": "shadow",
                    "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": True}],
                    "weights": {"material_loaded": 50, "predicted_finish": 50},
                    "minimum_mass_buffer_percent": 10,
                    "minimum_mass_buffer_g": 10,
                },
            },
        )
        assert create.status_code == 201, create.text
        rule_id = create.json()["rule_set_id"]

        sim = client.post(f"/api/production/v1/rules/{rule_id}/simulate", headers=headers, json={"plate_id": str(plate)})
        assert sim.status_code == 200, sim.text
        assert sim.json()["dry_run"] is True
        assert sim.json()["recommended_printer_id"] is not None

        pub = client.post(f"/api/production/v1/rules/{rule_id}/publish", headers=headers, json={"expected_revision": 1})
        assert pub.status_code == 200, pub.text
        epoch = pub.json()["event_epoch"]
        digest = create.json()["definition_digest"]

        intent = Intent("r-pg", "print_management.request_recompute", (("scope", "owner"),), 7)
        proj = str(uuid4())
        r1 = assignment_rules.execute_request_recompute(
            intent, projection_id=proj, expected_epoch=epoch, expected_digest=digest
        )
        assert r1["outcome"] == "ok"
        r2 = assignment_rules.execute_request_recompute(
            intent, projection_id=proj, expected_epoch=epoch, expected_digest=digest
        )
        assert r2["outcome"] == "duplicate"

        # S4-B2: assigning plate while shadow rule is published succeeds and records assignment_decision.
        assign_res = client.post(f"/api/production/v1/plates/{plate}/assign", headers=headers, json=_body)
        assert assign_res.status_code == 200, assign_res.text
        assert owner.execute(
            "SELECT count(*) FROM production.assignment_decision WHERE plate_id=%s", (plate,)
        ).fetchone()[0] >= 1


def test_pg_pm402_multi_spool_concurrency_supersession_and_expiry(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from datetime import timedelta
    from starlette.testclient import TestClient
    from spoolwarden.enterprise import store
    from spoolwarden.plugins.print_management import reservations
    from test_enterprise_pg_reservations import _ready_assignment

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=160)
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app) as client:
        allocs = [{"channel": 0, "spool_id": "7", "marker": "birth", "grams": 148.5}]
        res = client.post(f"/api/production/v1/plates/{plate}/assign", headers=headers, json={**body, "allocations": allocs})
        assert res.status_code == 200, res.text

        # Second concurrent assignment on same plate/spool must hold or conflict, never double-allocate.
        res2 = client.post(
            f"/api/production/v1/plates/{plate}/assign",
            headers=headers,
            json={**body, "attempt_id": str(uuid4()), "allocations": allocs},
        )
        assert res2.status_code in (409, 200)
        if res2.status_code == 200:
            assert res2.json()["attempt_id"] == body["attempt_id"]

    # Provisional load plan never creates an execution claim.
    with store.get("service").write.user(hashlib.sha256(tok.encode()).digest(), expected_user_id=uid) as (tx, _):
        lp = production_assignment.provisional_load_plan_upsert(
            tx,
            str(plate),
            body["printer_id"],
            "spoolman-main",
            1,
            [{"channel": 0, "spool_id": "7", "marker": "birth", "grams": "148.500"}],
            datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        assert lp["outcome"] == "ok"
        assert owner.execute("SELECT count(*) FROM production.attempt WHERE state='executing'").fetchone()[0] == 0

    # Expiring prestart reservations when expires_at is in the past releases held mass.
    owner.execute("UPDATE production.material_reservation SET expires_at = now() - interval '1 minute' WHERE state='held'")
    with store.get("service").write.user(hashlib.sha256(tok.encode()).digest(), expected_user_id=uid) as (tx, _):
        exp = assignment_reconcile.expire_prestart_reservations(tx)
        assert exp["outcome"] == "ok"
        assert exp["released_reservations"] >= 1
    assert owner.execute("SELECT count(*) FROM production.material_reservation WHERE state='held'").fetchone()[0] == 0

    # Review supersession invalidates held reservations matching review_id OR source_review_id.
    old_rev = owner.execute("SELECT review_id FROM production.material_load_review LIMIT 1").fetchone()[0]
    owner.execute(
        "UPDATE production.material_reservation SET state='held', source_review_id=%s WHERE attempt_id=%s",
        (old_rev, body["attempt_id"]),
    )
    qual, art = owner.execute(
        "SELECT qualification_id, artifact_id FROM production.material_load_review WHERE review_id=%s", (old_rev,)
    ).fetchone()
    checks = "dialect build_volume plate nozzle tools temperatures chamber material site_calendar operator_constraints".split()
    doc = {
        "qualification_id": str(qual),
        "artifact_id": str(art),
        "source_index": 1,
        "expected_revision": 1,
        "authority": owner.execute("SELECT authority_id FROM production.inventory_authority WHERE singleton").fetchone()[0],
        "generation": 1,
        "snapshot": {"configuration": "1" * 64, "tool": "T0", "slot": "A1", "mapping": "map/1", "physical_revision": "fixture/1"},
        "channels": [{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1", "location": "A1", "color": "black", "color_hex": "000000", "uncertainty_g": 0}],
        "requirements": dict.fromkeys(checks, "fixture-measurement"),
        "reviewer": "fixture-tech",
        "evidence": "superseded review",
        "valid_until": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    with owner.transaction(), owner.cursor() as cur:
        reservations.review(cur, doc)
    assert owner.execute("SELECT count(*) FROM production.material_reservation WHERE state='uncertain'").fetchone()[0] >= 1


def test_pg_at018_live_moonraker_cutover_and_bambu_terminal_settlement(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from spoolwarden.enterprise import store
    from test_enterprise_pg_reservations import _ready_assignment

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=180)
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(app) as client:
        res = client.post(f"/api/production/v1/plates/{plate}/assign", headers=headers, json=body)
        assert res.status_code == 200, res.text

    auth = owner.execute("SELECT authority_id FROM production.inventory_authority WHERE singleton").fetchone()[0]
    with store.get("service").write.task("production_cost_capture") as tx:
        # 180 lower - 148.5 reserved = 31.5 free; after 40g verified deduction (lower 140): 140 - 108.5 = 31.5.
        live = assignment_reconcile.reconcile_live_usage(
            tx,
            attempt_id=body["attempt_id"],
            authority_id=auth,
            generation=1,
            spool_id="7",
            marker="birth",
            confirmed_g=Decimal("40.000"),
            observed_lower_g=Decimal("140.000"),
            source_revision="mk-rev-1",
        )
        assert live["outcome"] == "ok"
        assert Decimal(str(live["free_g"])) == Decimal("31.500")

        # Unverified drop flags uncertain.
        bad = assignment_reconcile.reconcile_live_usage(
            tx,
            attempt_id=body["attempt_id"],
            authority_id=auth,
            generation=1,
            spool_id="7",
            marker="birth",
            confirmed_g=None,
            observed_lower_g=Decimal("100.000"),
            source_revision="mk-rev-bad",
        )
        assert bad["outcome"] == "uncertain"

    # Bambu terminal settlement after writer_confirmed usage_link.
    from datetime import timedelta
    ev_id = uuid4()
    us_id = uuid4()
    observed_at = datetime.now(timezone.utc)
    owner.execute(
        "INSERT INTO production.usage_source(evidence_id, owner_id, project_key, printer_id, registry_generation, enrollment, "
        "event_epoch, family, source_id, source_revision, observed_at, authority_id, authority_generation, spool_id, "
        "registration_marker, reported_g, status) "
        "VALUES(%s,%s,'',%s,1,1,gen_random_uuid(),'bambu','bambu-src',%s,%s,%s,1,'7','birth',108.5,'writer_confirmed')",
        (ev_id, uid, body["printer_id"], "b" * 64, observed_at, auth),
    )
    owner.execute(
        "INSERT INTO production.usage_input(usage_id, attempt_id, owner_id, project_key, authority_id, source_key, "
        "source_revision, observed_at, recorded_at, consumed_g, provisional_until, retain_until) "
        "VALUES(%s,%s,%s,'',%s,'bambu-src',%s,%s,%s,108.5,%s,%s)",
        (us_id, body["attempt_id"], uid, auth, "c" * 64, observed_at, observed_at, observed_at + timedelta(days=7), observed_at + timedelta(days=400)),
    )
    owner.execute(
        "INSERT INTO production.usage_link(usage_id, evidence_id, attempt_id, owner_id, project_key) VALUES(%s,%s,%s,%s,'')",
        (us_id, ev_id, body["attempt_id"], uid),
    )
    owner.execute("UPDATE production.material_reservation SET state='held' WHERE attempt_id=%s", (body["attempt_id"],))
    with store.get("service").write.task("production_cost_capture") as tx:
        term = assignment_reconcile.reconcile_terminal_usage(
            tx,
            attempt_id=body["attempt_id"],
            authority_id=auth,
            generation=1,
            spool_id="7",
            marker="birth",
        )
        assert term["outcome"] == "ok"
        assert term["consumed_count"] >= 1


def test_pg_at041_http_sse_pool_status_and_cursor_reset(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    headers = {"Authorization": f"Bearer {tok}"}
    pool_ep = uuid4()
    owner.execute(
        "UPDATE production.control SET event_epoch=coalesce(event_epoch, gen_random_uuid()), recovery_hold=false"
    )
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id, owner_id, pool_id, registry_generation, revision, config_digest) "
        "VALUES(%s,%s,'pool-pg',1,1,%s)",
        (f"pool-pg-{uuid4().hex[:8]}", uid, "1" * 64),
    )
    with pg_role_conn("sw_ctx") as ctx_conn:
        digest = ctx_conn.execute("SELECT ctx._production_endpoint_digest('pool','pool-pg',%s)", (uid,)).fetchone()[0]
    owner.execute(
        "INSERT INTO production.gateway_endpoint(endpoint_id, owner_id, slug, display_name, kind, pool_id, revision, enabled, binding_digest) "
        "VALUES(%s,%s,'pool-pg','Pool PG','pool','pool-pg',1,true,%s)",
        (pool_ep, uid, digest),
    )

    with TestClient(app) as client:
        st = client.get(f"/api/production/v1/gateway/endpoints/{pool_ep}/status", headers=headers)
        assert st.status_code == 200, st.text
        data = st.json()
        assert data["endpoint_kind"] == "pool"
        assert data["pool_state"] == "queued"
        cursor = data["cursor"]

        # Bump endpoint revision -> stale cursor must return 409 snapshot_required.
        owner.execute("UPDATE production.gateway_endpoint SET revision = revision + 1 WHERE endpoint_id=%s", (pool_ep,))
        ev = client.get(f"/api/production/v1/gateway/endpoints/{pool_ep}/events?cursor={cursor}", headers=headers)
        assert ev.status_code == 409, ev.text
        assert ev.json()["error"] == "snapshot_required"

    # S4-B4: collector_epoch rotation and sequence regression both raise PoolCursorResetRequired.
    with pg_store["service"].read.user(hashlib.sha256(tok.encode()).digest()) as (tx, _):
        pool_data = production_assignment.pool_status(tx, str(pool_ep))
    assert pool_data["outcome"] == "ok", pool_data
    secret = b"s4-pool-cursor-secret-32-bytes!!"
    ep_rev = int(pool_data["endpoint_revision"])
    ev_epoch = str(pool_data["event_epoch"])
    epoch_cursor = pool_endpoints.pool_cursor_token(
        secret,
        endpoint_id=str(pool_ep),
        endpoint_revision=ep_rev,
        event_epoch=ev_epoch,
        pool_data=pool_data,
        collector_epoch="ce-1",
        sequence=5,
    )
    assert pool_endpoints.validate_pool_cursor(
        epoch_cursor,
        secret,
        endpoint_id=str(pool_ep),
        endpoint_revision=ep_rev,
        event_epoch=ev_epoch,
        pool_data=pool_data,
        collector_epoch="ce-1",
        sequence=5,
    ) == 5
    with pytest.raises(pool_endpoints.PoolCursorResetRequired):
        pool_endpoints.validate_pool_cursor(
            epoch_cursor,
            secret,
            endpoint_id=str(pool_ep),
            endpoint_revision=ep_rev,
            event_epoch=ev_epoch,
            pool_data=pool_data,
            collector_epoch="ce-2",
            sequence=5,
        )
    with pytest.raises(pool_endpoints.PoolCursorResetRequired):
        pool_endpoints.validate_pool_cursor(
            epoch_cursor,
            secret,
            endpoint_id=str(pool_ep),
            endpoint_revision=ep_rev,
            event_epoch=ev_epoch,
            pool_data=pool_data,
            collector_epoch="ce-1",
            sequence=4,
        )


def test_pg_s4_b1_cross_owner_ro_and_unprivileged_denied(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from test_enterprise_pg_ctx_catalog_grants import _seed_role
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=180)
    with TestClient(app) as client:
        res = client.post(
            f"/api/production/v1/plates/{plate}/assign",
            headers={"Authorization": f"Bearer {tok}"},
            json=body,
        )
        assert res.status_code == 200, res.text

    auth = owner.execute("SELECT authority_id FROM production.inventory_authority WHERE singleton").fetchone()[0]
    suffix = uuid4().hex[:8]
    cross_role = f"s4_cross_{suffix}"
    ro_role = f"s4_ro_{suffix}"
    empty_role = f"s4_empty_{suffix}"
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, cross_role, {"production.reservations__resolve": 2})
        _seed_role(cur, ro_role, {"production.rules__view": 1})
        _seed_role(cur, empty_role, {})
        cross_uid, cross_tok = _login(cur, f"s4-cross-{suffix}", cross_role)
        ro_uid, ro_tok = _login(cur, f"s4-ro-{suffix}", ro_role)
        empty_uid, empty_tok = _login(cur, f"s4-empty-{suffix}", empty_role)

    writer = pg_store["service"].write
    with writer.user(hashlib.sha256(cross_tok.encode()).digest(), expected_user_id=cross_uid) as (tx, _):
        cross_res = production_assignment.reconcile_live_deduction(
            tx,
            body["attempt_id"],
            auth,
            1,
            "7",
            "birth",
            Decimal("10.000"),
            Decimal("170.000"),
            "mk-cross-denied",
        )
        assert cross_res == {"outcome": "denied"}

    with writer.user(hashlib.sha256(ro_tok.encode()).digest(), expected_user_id=ro_uid) as (tx, _):
        ro_res = production_assignment.outbox_advance(
            tx, "cursor-ro-denied", str(uuid4()), 1, "a" * 64, str(uuid4())
        )
        assert ro_res == {"outcome": "denied"}

    with writer.user(hashlib.sha256(empty_tok.encode()).digest(), expected_user_id=empty_uid) as (tx, _):
        empty_res = production_assignment.expire_prestart_reservations(tx, datetime.now(timezone.utc))
        assert empty_res == {"outcome": "denied"}


def test_pg_s4_b3_two_spool_single_channel_and_secondary_supersession(pg_store, pg_role_conn, tmp_path, monkeypatch):
    from datetime import timedelta
    from spoolwarden.plugins.print_management import reservations
    from spoolwarden.inventory_client import InventoryClient
    from test_enterprise_pg_reservations import _ready_assignment

    owner, uid, tok, _app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=90)
    auth = owner.execute("SELECT authority_id FROM production.inventory_authority WHERE singleton").fetchone()[0]

    spools_payload = [
        {
            "id": 7,
            "registered": "birth",
            "location": "A1",
            "remaining_weight": 90,
            "initial_weight": 1000,
            "used_weight": 910,
            "archived": False,
            "last_used": "",
            "filament": {"material": "PETG", "color_hex": "000000"},
        },
        {
            "id": 8,
            "registered": "birth-8",
            "location": "A2",
            "remaining_weight": 90,
            "initial_weight": 1000,
            "used_weight": 910,
            "archived": False,
            "last_used": "",
            "filament": {"material": "PETG", "color_hex": "000000"},
        },
    ]
    monkeypatch.setattr(
        InventoryClient,
        "_request",
        lambda _client, _method, _path, _body=None: [dict(s) for s in spools_payload],
    )

    plan = assignment_reconcile.plan_multi_spool(
        [{"channel": 0, "material": "PETG", "color_hex": "000000", "estimated_print_g": 120, "estimated_purge_g": 15}],
        [
            {
                "authority_id": auth,
                "spool_id": "7",
                "registration_marker": "birth",
                "stock": {"lower_g": "90.000", "material": "PETG", "color_hex": "000000"},
                "outstanding_g": "0.000",
                "uncertain_count": 0,
            },
            {
                "authority_id": auth,
                "spool_id": "8",
                "registration_marker": "birth-8",
                "stock": {"lower_g": "90.000", "material": "PETG", "color_hex": "000000"},
                "outstanding_g": "0.000",
                "uncertain_count": 0,
            },
        ],
        authority_id=auth,
    )
    assert plan["outcome"] == "ok", plan
    assert len(plan["allocations"]) == 2
    assert all(a["channel"] == 0 and isinstance(a["grams"], float) for a in plan["allocations"])
    allocs = [{**a, "location": "A2"} if a["spool_id"] == "8" else a for a in plan["allocations"]]

    old_rev = owner.execute("SELECT review_id FROM production.material_load_review LIMIT 1").fetchone()[0]
    proof = (hashlib.sha256(tok.encode()).digest(), uid)
    assign_res = reservations.assign(proof, plate, **body, allocations=allocs)
    assert assign_res["outcome"] == "ok", assign_res
    assert owner.execute(
        "SELECT count(*) FROM production.material_reservation WHERE attempt_id=%s AND state='held'",
        (body["attempt_id"],),
    ).fetchone()[0] == 2
    assert owner.execute(
        "SELECT count(*) FROM production.material_reservation "
        "WHERE attempt_id=%s AND review_id IS NULL AND source_review_id=%s AND state='held'",
        (body["attempt_id"], old_rev),
    ).fetchone()[0] == 1

    qual, art = owner.execute(
        "SELECT qualification_id, artifact_id FROM production.material_load_review WHERE review_id=%s", (old_rev,)
    ).fetchone()
    checks = "dialect build_volume plate nozzle tools temperatures chamber material site_calendar operator_constraints".split()
    doc = {
        "qualification_id": str(qual),
        "artifact_id": str(art),
        "source_index": 1,
        "expected_revision": 1,
        "authority": auth,
        "generation": 1,
        "snapshot": {"configuration": "1" * 64, "tool": "T0", "slot": "A1", "mapping": "map/1", "physical_revision": "fixture/1"},
        "channels": [{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1", "location": "A1", "color": "black", "color_hex": "000000", "uncertainty_g": 0}],
        "requirements": dict.fromkeys(checks, "fixture-measurement"),
        "reviewer": "fixture-tech",
        "evidence": "superseded multi-spool review",
        "valid_until": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    with owner.transaction(), owner.cursor() as cur:
        reservations.review(cur, doc)

    assert owner.execute(
        "SELECT count(*) FROM production.material_reservation WHERE attempt_id=%s AND state='held'",
        (body["attempt_id"],),
    ).fetchone()[0] == 0
    assert owner.execute(
        "SELECT count(*) FROM production.material_reservation "
        "WHERE attempt_id=%s AND review_id IS NULL AND source_review_id=%s AND state='uncertain'",
        (body["attempt_id"], old_rev),
    ).fetchone()[0] == 1
