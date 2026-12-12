"""X0027: the scoped browser read pins physical dispatch to the live attempt evidence."""
from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store.repos import production_dispatch, production_jobs
from test_print_management_dispatch import _CONFIG_DIGEST, _record_run_observation, _seed_dispatch_station


@pytest.mark.parametrize(("action", "state"), [("pause", "running"), ("cancel", "running"), ("resume", "paused")])
def test_x0027_only_current_scoped_attempt_proof_is_admitted(pg_store, pg_role_conn, action, state):
    db = pg_role_conn("sw_owner", autocommit=True)
    uid, operator, viewer, foreign, _, attempt, printer, circuit, _, epoch = _seed_dispatch_station(
        db, pg_store, initial_phase=state,
    )
    service = pg_store["service"]

    def read(token=operator, control=action, admission_epoch=epoch):
        digest = hashlib.sha256(token.encode()).digest()
        with service.read.user(digest, consistency="fresh") as (tx, _):
            return production_jobs.control_proof(tx, attempt, control, admission_epoch)

    assert read() is None
    observation = _record_run_observation(db, pg_store, attempt, printer, phase=state)
    proof = read()
    assert proof == {
        "attempt_id": str(attempt),
        "revision": 1,
        "state": state,
        "observation_id": str(observation),
        "circuit_id": str(circuit) if action == "resume" else None,
        "circuit_revision": 1 if action == "resume" else None,
    }
    assert read(token=viewer) is None
    assert read(token=foreign) is None
    assert read(admission_epoch=uuid4()) is None
    assert read(control="pause" if state == "paused" else "resume") is None

    with service.write.user(hashlib.sha256(operator.encode()).digest(), expected_user_id=uid) as (tx, _):
        cmd = production_dispatch.enqueue(
            tx, attempt, action, proof["revision"], uuid4(), epoch,
            observation_id=proof["observation_id"], confirm_intervention=action == "resume",
            circuit_id=proof["circuit_id"], circuit_revision=proof["circuit_revision"],
        )
    assert cmd["outcome"] == "ok", cmd
    with service.write.task("production_dispatch") as tx:
        lease = production_dispatch.claim(tx, cmd["command_id"], "x0027-worker", epoch)
        admission = production_dispatch.admit_send(
            tx, cmd["command_id"], lease["lease_generation"], "x0027-worker", epoch, _CONFIG_DIGEST,
            circuit if action == "resume" else None, 1 if action == "resume" else None,
        )
    assert admission["state"] == "send_admitted", admission

    db.execute(
        "UPDATE production.observation_checkpoint SET last_report=now()-interval '1 minute' WHERE printer_id=%s",
        (printer,),
    )
    assert read() is None
