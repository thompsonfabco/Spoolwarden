"""Typed Stage 4 assignment, rule, reconciliation, and pool status repository calls."""
from .. import jsonb


def rules_list(tx, pool=None, after=None, limit=50):
    """List scoped assignment rule revisions."""
    tx.cur.execute("SELECT ctx.production_rules_list(%s,%s,%s)", (pool, after, limit))
    return tx.cur.fetchone()[0]


def rule_get(tx, rule_set_id, action="view"):
    """Fetch one scoped assignment rule revision by ID."""
    tx.cur.execute("SELECT ctx.production_rule_get(%s,%s)", (rule_set_id, action))
    return tx.cur.fetchone()[0]


def recompute_policy_snapshot(tx, pool=None):
    """Fetch current published assignment policy snapshot for private outbox recompute."""
    tx.cur.execute("SELECT ctx.production_recompute_policy_snapshot(%s)", (pool,))
    return tx.cur.fetchone()[0]


def published_rules_in_tx(tx):
    """The published rule revisions (ids, numbers, digests; no definitions) read inside the caller's own transaction
    and connection under the Hub's dispatch task, in a savepoint that is rolled back, which restores the caller's
    context. None when the task context is refused (RTA-X0028)."""
    tx.cur.execute("SAVEPOINT sw_rule_stale")
    try:
        tx.cur.execute("SELECT ctx.begin_task('production_dispatch')")
        if tx.cur.fetchone()[0] is not True:
            return None
        return recompute_policy_snapshot(tx)
    finally:
        tx.cur.execute("ROLLBACK TO SAVEPOINT sw_rule_stale")
        tx.cur.execute("RELEASE SAVEPOINT sw_rule_stale")


def rule_create_draft(tx, logical_id, owner_id, project_key, pool_id, name, mode, definition, digest):
    """Create a validated immutable draft assignment rule revision."""
    tx.cur.execute(
        "SELECT api.production_rule_create_draft(%s,%s,%s,%s,%s,%s,%s,%s)",
        (logical_id, owner_id, project_key, pool_id, name, mode, jsonb(definition), digest),
    )
    return tx.cur.fetchone()[0]


def rule_publish(tx, rule_set_id, expected_revision):
    """Publish a draft rule revision atomically and supersede prior published revision."""
    tx.cur.execute("SELECT api.production_rule_publish(%s,%s)", (rule_set_id, expected_revision))
    return tx.cur.fetchone()[0]


def candidates_snapshot(tx, plate_id):
    """Read-only scoped snapshot for deterministic assignment evaluation."""
    tx.cur.execute("SELECT ctx.production_assignment_candidates_snapshot(%s)", (plate_id,))
    return tx.cur.fetchone()[0]


def decisions_list(tx, plate_id=None, limit=50):
    """List scoped assignment decisions for audit and override comparison."""
    tx.cur.execute("SELECT ctx.production_assignment_decisions_list(%s,%s)", (plate_id, limit))
    return tx.cur.fetchone()[0]


def record_decision(
    tx,
    plate_id,
    rule_set_id,
    rule_revision,
    definition_digest,
    event_epoch,
    plate_revision,
    mode,
    required_mass_g,
    input_snapshot,
    excluded_factors,
    active_weight_sum,
    candidates,
    recommended_printer_id,
    selected_printer_id=None,
    override_reason=None,
):
    """Persist an immutable assignment decision and emit a private assignment.decided event."""
    tx.cur.execute(
        "SELECT api.production_record_assignment_decision(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            plate_id,
            rule_set_id,
            rule_revision,
            definition_digest,
            event_epoch,
            plate_revision,
            mode,
            required_mass_g,
            jsonb(input_snapshot),
            list(excluded_factors),
            active_weight_sum,
            jsonb(candidates),
            recommended_printer_id,
            selected_printer_id,
            override_reason,
        ),
    )
    return tx.cur.fetchone()[0]


def provisional_load_plan_upsert(tx, plate_id, printer_id, authority_id, authority_generation, channels, expires_at):
    """Record a provisional multi-spool load plan without creating any execution claim."""
    tx.cur.execute(
        "SELECT api.production_provisional_load_plan_upsert(%s,%s,%s,%s,%s,%s)",
        (plate_id, printer_id, authority_id, authority_generation, jsonb(channels), expires_at),
    )
    return tx.cur.fetchone()[0]


def assign_plate_multi(
    tx,
    plate_id,
    printer_id,
    qualification_id,
    approval_id,
    attempt_id,
    revision,
    review_id,
    circuit_id,
    circuit_revision,
    epoch,
    sources,
    allocations,
):
    """Atomically reserve multi-channel / multi-spool allocations under canonical guard locks."""
    tx.cur.execute(
        "SELECT api.production_assign_plate_multi(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            plate_id,
            printer_id,
            qualification_id,
            approval_id,
            attempt_id,
            revision,
            review_id,
            circuit_id,
            circuit_revision,
            epoch,
            jsonb(sources),
            jsonb(allocations),
        ),
    )
    return tx.cur.fetchone()[0]


def expire_prestart_reservations(tx, now_at=None):
    """Release expired not-started reservations that have no command intent."""
    tx.cur.execute("SELECT api.production_expire_prestart_reservations(%s)", (now_at,))
    return tx.cur.fetchone()[0]


def reconcile_live_deduction(
    tx,
    attempt_id,
    authority_id,
    generation,
    spool_id,
    marker,
    confirmed_g,
    observed_lower_g,
    source_revision,
):
    """Advance reconciled_g monotonically for verified live Moonraker deductions."""
    tx.cur.execute(
        "SELECT api.production_reconcile_live_deduction(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            attempt_id,
            authority_id,
            generation,
            spool_id,
            marker,
            confirmed_g,
            observed_lower_g,
            source_revision,
        ),
    )
    return tx.cur.fetchone()[0]


def reconcile_terminal_usage(tx, attempt_id, authority_id, generation, spool_id, marker):
    """Retire held reservations to consumed when a writer_confirmed terminal link exists."""
    tx.cur.execute(
        "SELECT api.production_reconcile_terminal_usage(%s,%s,%s,%s,%s)",
        (attempt_id, authority_id, generation, spool_id, marker),
    )
    return tx.cur.fetchone()[0]


def reconcile_reservation_resolve(tx, reservation_id, action, evidence):
    """Settle an uncertain reservation as consumed, released or held again, with reviewer evidence."""
    tx.cur.execute(
        "SELECT api.production_reconcile_reservation_resolve(%s,%s,%s)",
        (reservation_id, action, evidence),
    )
    return tx.cur.fetchone()[0]


def outbox_advance(tx, cursor_name, event_epoch, last_sequence, rule_set_digest, projection_id):
    """Advance the private assignment outbox cursor and deduplicate shared projection IDs."""
    tx.cur.execute(
        "SELECT api.production_assignment_outbox_advance(%s,%s,%s,%s,%s)",
        (cursor_name, event_epoch, last_sequence, rule_set_digest, projection_id),
    )
    return tx.cur.fetchone()[0]


def pool_status(tx, endpoint_id):
    """Return scoped logical pool summary and authorized assigned-job bindings."""
    tx.cur.execute("SELECT ctx.production_pool_status(%s)", (endpoint_id,))
    return tx.cur.fetchone()[0]


def active_held_reservations(tx, limit=50, after=None):
    """Fetch one bounded page of active held reservations (after a reservation id) for background reconciliation."""
    tx.cur.execute("SELECT ctx.production_active_held_reservations(%s::uuid, %s::integer)", (after, limit))
    return tx.cur.fetchone()[0]


def latest_writer_confirmed_link(tx, attempt_id, spool_id):
    """Return the latest writer_confirmed terminal usage link for an attempt and spool."""
    tx.cur.execute("SELECT ctx.production_latest_writer_confirmed_link(%s,%s)", (attempt_id, spool_id))
    return tx.cur.fetchone()[0]
