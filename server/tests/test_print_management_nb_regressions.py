"""Regression tests for Stage 4 NB-3, Stage 4 NB-4, and Stage 5 NB-1 fixes."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.enterprise.store.repos import production_assignment, production_automation, production_dispatch
from spoolwarden.plugins.print_management import assignment_api, assignment_rules, service
from tests.test_print_management_stage5_automation_work_orders import (
    _pg_login,
    _pg_seed_automated_attempt,
    _pg_setup_env,
)


def test_nb3_candidates_rule_set_id_fails_closed_without_fallback(tmp_path, monkeypatch):
    import asyncio
    import json as _json
    from starlette.datastructures import QueryParams

    plate_id = uuid4()
    requested_rule_id = uuid4()

    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(
        config,
        "load",
        lambda: {
            **config.DEFAULTS,
            "modules": {"server": True, "enterprise": True, "print_management": True},
            "print_management": {"profile": "full_production"},
        },
    )
    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: None)
    monkeypatch.setattr(assignment_api, "_proof", lambda _req: (b"tok", "user-1"))
    monkeypatch.setattr(assignment_api, "_scoped", lambda _proof, fn: fn(object()))
    monkeypatch.setattr(
        production_assignment,
        "candidates_snapshot",
        lambda _tx, _plate: {
            "outcome": "ok",
            "plate": {"plate_id": str(plate_id), "owner_id": "user-1", "project_key": "p1"},
            "job": {"destination": None},
            "printers": [],
        },
    )
    monkeypatch.setattr(
        production_assignment,
        "rules_list",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("rules_list must not be called when rule_set_id is given")),
    )

    explicit_rule_set = {"rule_set_id": str(requested_rule_id), "rules": []}
    for outcome in ("denied", "not_found"):
        monkeypatch.setattr(
            production_assignment,
            "rule_get",
            lambda _tx, rid, _o=outcome: {"outcome": _o} if rid == requested_rule_id else {"outcome": "ok", "rule_set": explicit_rule_set},
        )
        expected_status = 403 if outcome == "denied" else 404
        req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path=f"/api/production/v1/plates/{plate_id}/candidates"),
            path_params={"id": str(plate_id)},
            query_params=QueryParams({"rule_set_id": str(requested_rule_id)}),
            headers={},
        )
        res = asyncio.run(assignment_api.handle(req))
        assert res.status_code == expected_status
        assert _json.loads(res.body)["error"] == outcome

    seen_rules: list[object] = []
    monkeypatch.setattr(
        production_assignment,
        "rule_get",
        lambda _tx, rid: {"outcome": "ok", "rule_set": explicit_rule_set} if rid == requested_rule_id else {"outcome": "not_found"},
    )
    monkeypatch.setattr(
        "spoolwarden.plugins.print_management.assignment_engine.evaluate",
        lambda _snap, rule: (
            seen_rules.append(rule)
            or SimpleNamespace(
                plate_id=str(plate_id),
                required_mass_g="0",
                excluded_factors=(),
                active_weight_sum="0",
                recommended_printer_id=None,
                candidates=(),
            )
        ),
    )
    ok_req = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path=f"/api/production/v1/plates/{plate_id}/candidates"),
        path_params={"id": str(plate_id)},
        query_params=QueryParams({"rule_set_id": str(requested_rule_id)}),
        headers={},
    )
    ok_res = asyncio.run(assignment_api.handle(ok_req))
    assert ok_res.status_code == 200
    assert seen_rules == [explicit_rule_set]


def test_nb4_request_recompute_deterministic_multi_rule_digest(monkeypatch):
    epoch = str(uuid4())
    rule_a = {
        "rule_set_id": "11111111-1111-1111-1111-111111111111",
        "revision": 2,
        "owner_id": "owner-a",
        "project_key": "proj-a",
        "pool_id": "pool-1",
        "event_epoch": epoch,
        "definition_digest": "a" * 64,
    }
    rule_b = {
        "rule_set_id": "22222222-2222-2222-2222-222222222222",
        "revision": 1,
        "owner_id": "owner-b",
        "project_key": "proj-b",
        "pool_id": "pool-1",
        "event_epoch": epoch,
        "definition_digest": "b" * 64,
    }

    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: None)

    @contextmanager
    def _fake_task(_name):
        yield object()

    monkeypatch.setattr(
        assignment_rules.store,
        "get",
        lambda _name: SimpleNamespace(write=SimpleNamespace(task=_fake_task)),
    )

    recorded_digests: list[str | None] = []

    def _fake_outbox(_tx, cursor_name, event_epoch, last_seq, rule_set_digest, projection_id):
        del cursor_name, event_epoch, last_seq, projection_id
        recorded_digests.append(rule_set_digest)
        return {"outcome": "ok", "rule_set_digest": rule_set_digest}

    monkeypatch.setattr(production_assignment, "outbox_advance", _fake_outbox)

    # Multi-rule snapshot in two different orderings must produce identical digests.
    for ordering in ([rule_a, rule_b], [rule_b, rule_a]):
        monkeypatch.setattr(
            production_assignment,
            "recompute_policy_snapshot",
            lambda _tx, pool=None, _rules=ordering: {"outcome": "ok", "event_epoch": epoch, "rules": list(_rules)},
        )
        intent = SimpleNamespace(arguments=(("scope", "fleet"), ("pool", "pool-1")), event_id=1)
        res = assignment_rules.execute_request_recompute(intent, expected_epoch=epoch)
        assert res["outcome"] == "ok"

    assert len(recorded_digests) == 2
    assert recorded_digests[0] == recorded_digests[1]
    expected_entries = [
        [rule_a["rule_set_id"], rule_a["revision"], rule_a["definition_digest"]],
        [rule_b["rule_set_id"], rule_b["revision"], rule_b["definition_digest"]],
    ]
    expected_multi_digest = hashlib.sha256(
        json.dumps(expected_entries, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    assert recorded_digests[0] == expected_multi_digest

    # Filtering by owner_id narrows to single rule and uses its definition_digest directly.
    intent_single = SimpleNamespace(arguments=(("scope", "owner-b"), ("owner_id", "owner-b")), event_id=2)
    res_single = assignment_rules.execute_request_recompute(intent_single, expected_epoch=epoch)
    assert res_single["outcome"] == "ok"
    assert recorded_digests[-1] == rule_b["definition_digest"]


def test_nb4_request_recompute_empty_matched_fails_closed(monkeypatch):
    epoch = str(uuid4())
    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: None)

    @contextmanager
    def _fake_task(_name):
        yield object()

    monkeypatch.setattr(
        assignment_rules.store,
        "get",
        lambda _name: SimpleNamespace(write=SimpleNamespace(task=_fake_task)),
    )
    monkeypatch.setattr(
        production_assignment,
        "recompute_policy_snapshot",
        lambda _tx, pool=None: {"outcome": "ok", "event_epoch": epoch, "rules": []},
    )
    monkeypatch.setattr(
        production_assignment,
        "outbox_advance",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("outbox_advance must not run when zero rules match")),
    )
    intent = SimpleNamespace(arguments=(("scope", "fleet"), ("pool", "pool-1")), event_id=1)
    res = assignment_rules.execute_request_recompute(
        intent,
        expected_epoch=epoch,
        expected_digest="c" * 64,
    )
    assert res == {"outcome": "stale_digest"}


def test_nb1_pg_pool_automation_grant_claim_returns_per_printer_exclusion_mode(pg_store, pg_role_conn, tmp_path, monkeypatch):
    owner, epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    admin_id, admin_tok = _pg_login(owner, pg_role_conn, "nb1-admin", "administrator", aal=2)
    seeded_a = _pg_seed_automated_attempt(
        owner,
        pg_store,
        admin_id,
        pool_id="pool-nb1",
        exclusion_mode="external_exclusion",
    )
    seeded_b = _pg_seed_automated_attempt(
        owner,
        pg_store,
        admin_id,
        pool_id="pool-nb1",
        exclusion_mode="conditional_device_guard",
    )
    now = datetime.now(timezone.utc)
    with pg_store["service"].write.user(admin_tok, expected_user_id=admin_id) as (tx, _):
        armed = production_automation.arm(
            tx,
            scope_kind="pool",
            scope_id="pool-nb1",
            actions=["stage", "start"],
            window_start=now - timedelta(minutes=1),
            window_end=now + timedelta(hours=1),
            policy_revision=1,
            qualification_id=seeded_a["qualification_id"],
            exclusion_id=seeded_a["exclusion_id"],
        )
    assert armed["outcome"] == "ok"

    with pg_store["service"].write.task("production_automation") as tx:
        enq = production_automation.enqueue_automated_command(
            tx,
            attempt_id=seeded_b["attempt_id"],
            action="start",
            attempt_revision=seeded_b["attempt_revision"],
            operation_key=uuid4(),
            epoch=epoch,
            readiness_id=seeded_b["readiness_id"],
            config_revision=seeded_b["configuration_revision"],
            grant_id=armed["grant_id"],
            latch_generation=armed["latch_generation"],
        )
    assert enq["outcome"] == "ok"

    with pg_store["service"].write.task("production_dispatch") as tx:
        claimed = production_dispatch.claim(tx, enq["command_id"], "worker-nb1", epoch, 60)
    assert claimed["outcome"] == "ok"
    assert claimed["grant_scope_kind"] == "pool"
    assert claimed["exclusion_mode"] == "conditional_device_guard"

    with pg_store["service"].write.task("production_dispatch") as tx:
        admitted = production_dispatch.admit_send(
            tx,
            enq["command_id"],
            claimed["lease_generation"],
            "worker-nb1",
            epoch,
            seeded_b["configuration_digest"],
        )
    assert admitted["outcome"] == "ok"
    assert admitted["exclusion_mode"] == "conditional_device_guard"
