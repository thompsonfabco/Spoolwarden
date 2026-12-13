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
        principal, _ENDPOINT, _cmd("resume", observation_id=observation, confirm_intervention=True, circuit_id=str(uuid4()),
                                   circuit_revision=1), epoch_fn=lambda: str(uuid4())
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


def _spools(second_hex: str = "000000", first_location: str = "A1", second_location: str = "A2",
            second_remaining: int = 90) -> list[dict]:
    """Two inventory spools of the same material for the multi-spool tests."""
    def one(spool_id, marker, location, hex_, remaining=90):
        return {"id": spool_id, "registered": marker, "location": location, "remaining_weight": remaining, "initial_weight": 1000,
                "used_weight": 1000 - remaining, "archived": False, "last_used": "", "filament": {"material": "PETG", "color_hex": hex_}}
    return [one(7, "birth", first_location, "000000"), one(8, "birth-8", second_location, second_hex, second_remaining)]


def _assign_two(pg_store, pg_role_conn, tmp_path, monkeypatch, *, spools, review_channels, order):
    """Run a two-spool assignment; `order` lists (spool id, marker, sequence, location) in allocation order."""
    from spoolwarden.inventory_client import InventoryClient
    from spoolwarden.plugins.print_management import reservations
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_stage4_assignment import _setup_pg_app

    owner, uid, tok, _app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=90, review_channels=review_channels)
    monkeypatch.setattr(InventoryClient, "_request", lambda _c, _m, _p, _b=None: [dict(s) for s in spools])
    allocs = [{"channel": 0, "spool_id": sid, "marker": marker, "spool_sequence": seq, "location": where,
               "grams": 80.0 if len(order) > 1 and seq == 0 else 70.0 if len(order) > 1 else 150.0} for sid, marker, seq, where in order]
    return reservations.assign((hashlib.sha256(tok.encode()).digest(), uid), plate, **body, allocations=allocs)


_REVIEW_WITH_HEX = [{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1", "location": "A1", "color": "black",
                     "color_hex": "000000", "uncertainty_g": 0}]  # review that records the colour code
_REVIEW_NO_HEX = [{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1", "location": "A1", "color": "black",
                   "uncertainty_g": 0}]  # review that records the colour name only


def test_x0049_two_spools_with_the_reviewed_one_first_are_accepted(pg_store, pg_role_conn, tmp_path, monkeypatch):
    res = _assign_two(pg_store, pg_role_conn, tmp_path, monkeypatch, spools=_spools(), review_channels=_REVIEW_WITH_HEX,
                      order=[("7", "birth", 0, "A1"), ("8", "birth-8", 1, "A2")])
    assert res["outcome"] == "ok", res


def test_x0049_an_unreviewed_spool_cannot_be_the_primary(pg_store, pg_role_conn, tmp_path, monkeypatch):
    # the reviewed spool 7 was moved away and spool 8 now sits in the reviewed slot A1
    res = _assign_two(pg_store, pg_role_conn, tmp_path, monkeypatch,
                      spools=_spools(first_location="A2", second_location="A1", second_remaining=200),
                      review_channels=_REVIEW_WITH_HEX, order=[("8", "birth-8", 0, "A1")])
    assert res["outcome"] == "held" and res["reason_code"] == "material_unavailable", res


def test_x0049_a_further_spool_of_another_colour_is_refused_when_the_review_has_no_hex(pg_store, pg_role_conn, tmp_path, monkeypatch):
    res = _assign_two(pg_store, pg_role_conn, tmp_path, monkeypatch, spools=_spools(second_hex="FF0000"),
                      review_channels=_REVIEW_NO_HEX, order=[("7", "birth", 0, "A1"), ("8", "birth-8", 1, "A2")])
    assert res["outcome"] == "held" and res["reason_code"] == "material_unavailable", res


def _digest(tok: str) -> bytes:
    """The session digest the store layer opens a user session with."""
    return hashlib.sha256(tok.encode()).digest()


def test_x0049_provisional_load_plan_writes_are_serialized(pg_store, pg_role_conn, tmp_path, monkeypatch):
    import psycopg

    from spoolwarden.enterprise.store.repos import production_assignment
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_stage4_assignment import _setup_pg_app

    owner, uid, tok, _app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch)
    plate, body, _set_rem = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=160)
    channels = [{"channel": 0, "spool_id": "7", "marker": "birth", "grams": "148.500"}]
    expires = datetime.now(timezone.utc) + timedelta(minutes=10)

    def _upsert(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (_digest(tok),))
            return production_assignment.provisional_load_plan_upsert(
                SimpleNamespace(cur=cur), str(plate), body["printer_id"], "inventory-main", 1, channels, expires
            )

    first, second = pg_role_conn("sw_service_w"), pg_role_conn("sw_service_w")
    with first.transaction():
        assert _upsert(first)["outcome"] == "ok"  # held open: the lock stays until commit
        with pytest.raises(psycopg.errors.LockNotAvailable):
            with second.transaction():
                second.execute("SET LOCAL lock_timeout = '400ms'")
                _upsert(second)
    count = owner.execute("SELECT count(*) FROM production.provisional_load_plan WHERE plate_id=%s AND status='provisional'", (plate,))
    assert count.fetchone()[0] == 1


def test_x0049_two_drafts_published_at_once_leave_one_published(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Guard for the publish half of the row: two drafts published at once end with one published (not reproduced as a fault)."""
    from spoolwarden.enterprise.store.repos import production_assignment
    from test_print_management_stage4_assignment import _setup_pg_app

    owner, uid, tok, _app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch, role="administrator")
    definition = {"schema_version": 1, "mode": "shadow", "hard_filters": [], "weights": {"material_loaded": 100}}
    drafts = []
    with pg_store["service"].write.user(_digest(tok), expected_user_id=uid) as (tx, _):
        for name in ("race-a", "race-b"):
            made = production_assignment.rule_create_draft(tx, None, uid, "", None, name, "shadow", definition, "a" * 64)
            assert made["outcome"] == "ok", made
            drafts.append(made["rule_set_id"])

    first, second = pg_role_conn("sw_service_w"), pg_role_conn("sw_service_w")
    results: dict[str, object] = {}

    def _publish(conn, rule_id):
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (_digest(tok),))
            return production_assignment.rule_publish(SimpleNamespace(cur=cur), rule_id, 1)

    def _second():
        try:
            results["second"] = _publish(second, drafts[1])
        except Exception as exc:  # noqa: BLE001 - the test reports whatever the second publication did
            results["second"] = exc

    with first.transaction(), first.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (_digest(tok),))
        results["first"] = production_assignment.rule_publish(SimpleNamespace(cur=cur), drafts[0], 1)
        racer = threading.Thread(target=_second)
        racer.start()
        time.sleep(0.6)  # the second publication is now waiting on the first
    racer.join(15)
    assert results["first"]["outcome"] == "ok"
    assert isinstance(results["second"], dict) and results["second"]["outcome"] == "ok", results["second"]
    rows = owner.execute("SELECT count(*) FROM production.assignment_rule_set WHERE status='published' AND owner_id=%s", (uid,))
    assert rows.fetchone()[0] == 1
