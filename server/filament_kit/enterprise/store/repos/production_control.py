"""Typed production control, circuit policy, and dispatch configuration queries."""
from .. import jsonb


def record_recovery_hold_cleared(cur, source_key, evidence):
    """Record the root-only recovery hold clearance event in production.private_event."""
    cur.execute(
        "INSERT INTO production.private_event "
        "(kind, owner_id, occurred_at, source, source_key, payload) "
        "VALUES ('policy.changed', 'root', clock_timestamp(), 'admission_anchor', %s, %s)",
        (source_key, jsonb({"action": "clear_recovery_hold", "evidence": evidence})),
    )


def list_circuits(tx):
    """Return all versioned static electrical circuit policies."""
    tx.cur.execute("SELECT ctx.production_circuit_list()")
    return tx.cur.fetchone()[0]


def review_circuit(
    tx,
    circuit_id,
    expected_revision,
    usable_budget_w,
    external_allowance_w,
    members,
    source_circuit_id,
    source_revision,
    evidence,
):
    """Create or revise a versioned static electrical circuit policy."""
    tx.cur.execute(
        "SELECT api.production_review_circuit(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            circuit_id,
            expected_revision,
            usable_budget_w,
            external_allowance_w,
            None if members is None else jsonb(members),
            source_circuit_id,
            source_revision,
            evidence,
        ),
    )
    return tx.cur.fetchone()[0]


def printer_control_state(tx, printer_id):
    """Return the production control state for a printer."""
    tx.cur.execute("SELECT ctx.production_printer_control_state(%s)", (printer_id,))
    row = tx.cur.fetchone()
    return row[0] if row else None


def dispatch_configuration(tx, printer_id, attempt_id, observed):
    """Record and validate the observed printer configuration fingerprint for an attempt."""
    tx.cur.execute("SELECT api.production_dispatch_configuration(%s,%s,%s)", (printer_id, attempt_id, observed))
    return tx.cur.fetchone()[0] is True
