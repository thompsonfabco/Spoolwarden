"""Gateway pause, resume and cancel: a resume needs its circuit, and a command built from the endpoint status passes the
send admission (RTA-X0026)."""
from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store.repos import production_dispatch, production_gateway_clients, production_gateway_status
from spoolwarden.plugins.print_management.gateway import commands

_ATTEMPT = str(uuid4())  # attempt id the command bodies name


def _resume(**extra) -> dict:
    """A gateway resume body with the observation proof and its confirmation."""
    return {"action": "resume", "attempt_id": _ATTEMPT, "attempt_revision": 2, "operation_key": str(uuid4()),
            "observation_id": str(uuid4()), "confirm_intervention": True, **extra}


@pytest.mark.parametrize("extra", [{}, {"circuit_id": str(uuid4())}, {"circuit_revision": 1}])
def test_x0026_a_gateway_resume_without_its_circuit_is_refused_before_anything_is_queued(extra):
    """The send admission rejects every resume whose command names no circuit, so a queued one could never run:
    the route used to answer 202 for it. It is refused up front now, with its own code."""
    with pytest.raises(commands.ParserRejection) as exc:
        commands.validate_command_payload(_resume(**extra))
    assert (exc.value.status_code, exc.value.error_code) == (422, "circuit_required")


def test_x0026_a_gateway_resume_with_its_circuit_and_the_other_controls_are_still_accepted():
    circuit = str(uuid4())
    cmd = commands.validate_command_payload(_resume(circuit_id=circuit, circuit_revision=3))
    assert (cmd["circuit_id"], cmd["circuit_revision"]) == (circuit, 3)
    for action in ("pause", "cancel", "start"):
        body = {"action": action, "attempt_id": _ATTEMPT, "attempt_revision": 2, "operation_key": str(uuid4())}
        assert commands.validate_command_payload(body)["action"] == action


def _bind_gateway_endpoint(db, root, uid, printer):
    """An enabled physical gateway endpoint bound to `printer`, with the binding digest the status read checks."""
    endpoint = str(uuid4())
    db.execute("INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
               "VALUES(%s::uuid, %s, %s, 1, true)", (endpoint, str(printer), uid))
    db.execute("INSERT INTO production.gateway_endpoint(endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, "
               "revision, enabled) VALUES(%s::uuid, %s, %s, 'Endpoint ml', 'physical', %s::uuid, 1, true)",
               (endpoint, uid, f"ep-ml-{endpoint[:8]}", endpoint))
    digest = root.execute("SELECT ctx._production_endpoint_digest('physical', %s, %s)", (str(printer), uid)).fetchone()[0]
    db.execute("UPDATE production.gateway_endpoint SET binding_digest = %s WHERE endpoint_id = %s", (digest, endpoint))
    return endpoint


@pytest.mark.parametrize(("action", "state"), [("pause", "running"), ("cancel", "running"), ("resume", "paused")])
def test_x0026_a_gateway_command_built_from_the_status_read_passes_the_send_admission(pg_store, pg_role_conn, action, state):
    """End to end: the observation the endpoint status serves is the proof the send admission accepts, for every
    control a gateway client sends. Resume also names the printer's circuit, which the send admission requires."""
    from test_print_management_dispatch import _CONFIG_DIGEST, _record_run_observation, _seed_dispatch_station

    db, root = pg_role_conn("sw_owner", autocommit=True), pg_role_conn("postgres", autocommit=True)
    uid, operator, _viewer, _foreign, _, attempt, printer, circuit, _, epoch = _seed_dispatch_station(
        db, pg_store, initial_phase=state,
    )
    endpoint = _bind_gateway_endpoint(db, root, uid, printer)
    observation = _record_run_observation(db, pg_store, attempt, printer, phase=state)
    digest = hashlib.sha256(operator.encode()).digest()
    service = pg_store["service"]
    with service.read.user(digest, consistency="fresh") as (tx, _):
        block = production_gateway_status.status_context(tx, endpoint)["attempt"]
    assert block["attempt_id"] == str(attempt) and block["observation_id"] == str(observation), block

    with service.write.user(digest, expected_user_id=uid) as (tx, _):
        cmd = production_gateway_clients.gateway_enqueue_command(
            tx, endpoint_id=endpoint, attempt_id=block["attempt_id"], action=action,
            attempt_revision=block["attempt_revision"], operation_key=str(uuid4()), epoch=str(epoch),
            observation_id=block["observation_id"], confirm_intervention=action == "resume",
            circuit_id=str(circuit) if action == "resume" else None, circuit_revision=1 if action == "resume" else None,
        )
    assert cmd["outcome"] == "ok", cmd
    with service.write.task("production_dispatch") as tx:
        lease = production_dispatch.claim(tx, cmd["command_id"], "ml-worker", epoch)
        admission = production_dispatch.admit_send(
            tx, cmd["command_id"], lease["lease_generation"], "ml-worker", epoch, _CONFIG_DIGEST,
            circuit if action == "resume" else None, 1 if action == "resume" else None,
        )
    assert admission["state"] == "send_admitted", admission


@pytest.mark.parametrize(("action", "state"), [("pause", "running"), ("resume", "paused")])
def test_x0026_a_bound_service_account_command_through_the_route_passes_the_send_admission(pg_store, pg_role_conn, action,
                                                                                           state):
    """The gateway command route's own code (body check, binding, client policy, scoped write as the service account)
    with the status the service account reads: the command reaches the send admission. The HTTP layer in front of it
    (token middleware, body read) is not part of this test."""
    from datetime import datetime, timedelta, timezone

    from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
    from test_print_management_dispatch import _CONFIG_DIGEST, _record_run_observation, _seed_dispatch_station

    db, root = pg_role_conn("sw_owner", autocommit=True), pg_role_conn("postgres", autocommit=True)
    uid, _operator, _viewer, _foreign, _, attempt, printer, circuit, _, epoch = _seed_dispatch_station(
        db, pg_store, initial_phase=state,
    )
    endpoint = _bind_gateway_endpoint(db, root, uid, printer)
    sa_id, token = f"sa_ml{uuid4().hex[:12]}", hashlib.sha256(uuid4().bytes).digest()  # the client-side token hash
    db.execute("INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
               "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
               (sa_id, uid, sa_id, hashlib.sha256(token).digest(), datetime.now(timezone.utc) + timedelta(days=1), uid))
    with pg_store["helper"].write.helper() as tx:
        bound = production_gateway_clients.upsert_binding(
            tx, service_account_id=sa_id, owner_id=uid, client_kind="native_slicer", allowed_endpoints=(endpoint,),
            allowed_projects=("",), allowed_operations=("status", "control"), require_mtls=False)
    assert bound["outcome"] == "ok", bound
    _record_run_observation(db, pg_store, attempt, printer, phase=state)
    with pg_store["service"].read.service_account(token, "127.0.0.1", consistency="fresh") as (tx, _):
        block = production_gateway_status.status_context(tx, endpoint)["attempt"]
    assert block is not None and block["observation_id"], block

    body = {"action": action, "attempt_id": block["attempt_id"], "attempt_revision": block["attempt_revision"],
            "operation_key": str(uuid4()), "observation_id": block["observation_id"]}
    if action == "resume":
        body.update(confirm_intervention=True, circuit_id=str(circuit), circuit_revision=1)
    principal = PrincipalProof(token, "service_account", sa_id, uid, "127.0.0.1", False)
    status, res = commands.dispatch_gateway_command(principal, endpoint, commands.validate_command_payload(body),
                                                    epoch_fn=lambda: str(epoch))
    assert status == 202, res
    with pg_store["service"].write.task("production_dispatch") as tx:
        lease = production_dispatch.claim(tx, res["command_id"], "ml-worker", epoch)
        admission = production_dispatch.admit_send(
            tx, res["command_id"], lease["lease_generation"], "ml-worker", epoch, _CONFIG_DIGEST,
            circuit if action == "resume" else None, 1 if action == "resume" else None,
        )
    assert admission["state"] == "send_admitted", admission
