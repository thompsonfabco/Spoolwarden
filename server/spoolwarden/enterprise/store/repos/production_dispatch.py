"""Typed production dispatch, reconciliation, and maintenance clear operations."""
from .. import jsonb

DEFAULT_LEASE_SECONDS = 30  # Default worker lease duration in seconds when claiming a command.
DEFAULT_REAP_LIMIT = 50  # Default batch size for reaping expired command leases.


def enqueue(
    tx,
    attempt_id,
    action,
    attempt_revision,
    operation_key,
    epoch,
    readiness_id=None,
    observation_id=None,
    confirm_intervention=False,
    circuit_id=None,
    circuit_revision=None,
    config_revision=None,
):
    """Enqueue a manual execution command for an attempt."""
    tx.cur.execute(
        "SELECT api.production_enqueue_command(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            attempt_id,
            action,
            attempt_revision,
            operation_key,
            epoch,
            readiness_id,
            observation_id,
            confirm_intervention,
            circuit_id,
            circuit_revision,
            config_revision,
        ),
    )
    return tx.cur.fetchone()[0]


def claim(tx, command_id, worker, epoch, lease_s=DEFAULT_LEASE_SECONDS):
    """Claim a pending command outbox item for a dispatch worker."""
    tx.cur.execute(
        "SELECT api.production_claim_command(%s,%s,%s,%s)",
        (command_id, worker, epoch, lease_s),
    )
    return tx.cur.fetchone()[0]


def release_lease(tx, command_id, expected_gen, worker):
    """Release an un-admitted command lease back to pending."""
    tx.cur.execute(
        "SELECT api.production_release_command_lease(%s,%s,%s)",
        (command_id, expected_gen, worker),
    )
    return tx.cur.fetchone()[0]


def admit_send(
    tx,
    command_id,
    expected_gen,
    worker,
    epoch,
    observed_config=None,
    circuit_id=None,
    circuit_revision=None,
):
    """Admit a claimed command for physical send after re-verifying all gates."""
    tx.cur.execute(
        "SELECT api.production_admit_command_send(%s,%s,%s,%s,%s,%s,%s)",
        (command_id, expected_gen, worker, epoch, observed_config, circuit_id, circuit_revision),
    )
    return tx.cur.fetchone()[0]


def record_outcome(tx, command_id, expected_gen, worker, outcome, detail=None):
    """Record worker outcome (acknowledged, confirmed, rejected, or uncertain) for a command."""
    tx.cur.execute(
        "SELECT api.production_record_command_outcome(%s,%s,%s,%s,%s)",
        (command_id, expected_gen, worker, outcome, None if detail is None else jsonb(detail)),
    )
    return tx.cur.fetchone()[0]


def stored_run_identity(tx, attempt_id):
    """The run the Hub recorded for an attempt the caller may see; None when it recorded none."""
    tx.cur.execute("SELECT run_identity FROM v_self.production_attempt WHERE attempt_id=%s", (attempt_id,))
    row = tx.cur.fetchone()
    return row[0] if row else None


def reconcile_attempt(
    tx,
    attempt_id,
    revision,
    target_state,
    run_identity,
    evidence,
    command_id=None,
    command_outcome=None,
):
    """Reconcile an uncertain attempt (and optional uncertain command) to a proven state."""
    tx.cur.execute(
        "SELECT api.production_reconcile_attempt(%s,%s,%s,%s,%s,%s,%s)",
        (attempt_id, revision, target_state, run_identity, evidence, command_id, command_outcome),
    )
    return tx.cur.fetchone()[0]


def reap_stale(tx, epoch, limit=DEFAULT_REAP_LIMIT):
    """Reap expired command leases in the given delivery epoch."""
    tx.cur.execute(
        "SELECT api.production_reap_stale_commands(%s,%s)",
        (epoch, limit),
    )
    return tx.cur.fetchone()[0]


def get_command(tx, command_id):
    """Return the sanitized command view for an authorized user."""
    tx.cur.execute("SELECT ctx.production_command_get(%s)", (command_id,))
    return tx.cur.fetchone()[0]


def clear_maintenance_with_completion(tx, printer_id, reason, revision, completion_id):
    """Clear a printer maintenance lock with a required completion reference."""
    tx.cur.execute(
        "SELECT api.production_maintenance_clear(%s,%s,%s,%s)",
        (printer_id, reason, revision, completion_id),
    )
    return tx.cur.fetchone()[0]
