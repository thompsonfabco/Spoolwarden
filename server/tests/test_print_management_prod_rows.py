"""Regression tests for the production telemetry, gateway control and assignment rows of release 0.8.2."""
from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden.plugins.print_management.gateway import commands
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof

_ENDPOINT = str(uuid4())  # endpoint id used by the command-route tests
_ATTEMPT = str(uuid4())  # attempt id used by the command-route tests


def _telemetry_item(sequence: int) -> dict:
    """One valid telemetry sample envelope."""
    return {
        "owner_id": "owner-x0023", "source_kind": "meter", "source_id": "meter-1", "provider": "fixture",
        "acquisition_id": "acq-1", "boot_epoch": "boot-1", "source_sequence": sequence, "sequence_origin": "device",
        "observed_at_utc": "2026-06-01T10:00:00+00:00", "time_origin": "device", "quantity": "power_w", "unit": "W",
        "numeric_value": "120", "power_w": "120", "quality": "valid", "calibration_revision": "cal-1",
    }


def test_x0023_a_batch_with_a_bad_element_writes_nothing(pg_role_conn):
    from spoolwarden.enterprise.store.repos import production_analytics

    writer = pg_role_conn("sw_service_w", autocommit=True)
    owner = pg_role_conn("sw_owner", autocommit=True)
    before = owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0]
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_telemetry_ingest')")
        res = production_analytics.ingest_samples(SimpleNamespace(cur=cur), [_telemetry_item(1), "not an object"])
    assert res == {"outcome": "invalid"}
    assert owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0] == before
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_telemetry_ingest')")
        good = production_analytics.ingest_samples(SimpleNamespace(cur=cur), [_telemetry_item(1), _telemetry_item(2)])
    assert good["outcome"] == "ok" and good["inserted"] == 2
    assert owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0] == before + 2


def _cmd(action: str, **extra) -> dict:
    """A validated gateway command body."""
    body = {"action": action, "attempt_id": _ATTEMPT, "attempt_revision": 3, "operation_key": str(uuid4()), **extra}
    return commands.validate_command_payload(body)


def test_x0026_command_route_forwards_the_observation_and_confirmation(monkeypatch):
    seen = {}

    def _enqueue(_tx, **kw):
        seen.update(kw)
        return {"outcome": "ok", "command_id": str(uuid4()), "state": "pending", "revision": 1}

    monkeypatch.setattr(commands.production_gateway_clients, "gateway_enqueue_command", _enqueue)
    monkeypatch.setattr(commands.companion_auth, "scoped_write_tx", lambda *_a, **kw: kw["callback"](object(), {"actor_id": "usr_1"}))
    monkeypatch.setattr(commands.companion_auth, "resolve_companion_actor", lambda *_a, **_kw: {"actor_id": "usr_1"})
    principal = PrincipalProof(b"a" * 32, "user", "usr_1", "usr_1", "127.0.0.1", True)
    observation = str(uuid4())
    status, _ = commands.dispatch_gateway_command(
        principal, _ENDPOINT, _cmd("resume", observation_id=observation, confirm_intervention=True), epoch_fn=lambda: str(uuid4())
    )
    assert status == 202
    assert seen["observation_id"] == observation and seen["confirm_intervention"] is True
    status, _ = commands.dispatch_gateway_command(
        principal, _ENDPOINT, _cmd("pause", observation_id=observation), epoch_fn=lambda: str(uuid4())
    )
    assert status == 202
    assert seen["observation_id"] == observation and seen["confirm_intervention"] is False


def test_x0026_the_payload_takes_a_uuid_observation_and_a_real_boolean():
    for bad in ({"observation_id": "not-a-uuid"}, {"observation_id": 7}, {"confirm_intervention": "false"}, {"confirm_intervention": 0}):
        with pytest.raises(commands.ParserRejection) as exc:
            _cmd("pause", **bad)
        assert exc.value.status_code == 422, bad
    assert _cmd("pause")["confirm_intervention"] is False


def test_x0026_the_sql_demands_the_proof_the_send_admission_checks(pg_role_conn):
    writer = pg_role_conn("sw_service_w", autocommit=True)

    def _call(action, observation, confirm):
        with writer.transaction(), writer.cursor() as cur:
            cur.execute(
                "SELECT api.production_gateway_enqueue_command(%s::uuid, %s::uuid, %s, 3, %s::uuid, %s::uuid, NULL, NULL, NULL, NULL,"
                " %s::uuid, %s::boolean)",
                (_ENDPOINT, _ATTEMPT, action, str(uuid4()), str(uuid4()), observation, confirm),
            )
            return cur.fetchone()[0]

    assert _call("pause", None, False) == {"outcome": "invalid", "reason_code": "observation_required"}
    assert _call("cancel", None, False)["reason_code"] == "observation_required"
    assert _call("resume", str(uuid4()), False)["reason_code"] == "confirmation_mismatch"
    assert _call("pause", str(uuid4()), True)["reason_code"] == "confirmation_mismatch"
    assert _call("stage", str(uuid4()), False) == {"outcome": "invalid"}
    assert _call("pause", str(uuid4()), False)["outcome"] != "invalid"  # goes on to the actor and attempt checks
