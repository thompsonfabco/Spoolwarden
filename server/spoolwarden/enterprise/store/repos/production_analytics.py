"""Scoped Stage 6 telemetry, metering, energy attribution, maintenance, and analytics repo."""
from datetime import datetime

from .. import jsonb


def webhook_events(tx, limit=25):
    """Lock the next private outbox page until the caller commits local enqueue work."""
    tx.cur.execute("SELECT api.production_webhook_events(%s::integer)", (limit,))
    return tx.cur.fetchone()[0]


def advance_webhook_cursor(tx, event_epoch, stream_sequence):
    """Acknowledge only events returned to this transaction."""
    tx.cur.execute("SELECT api.production_advance_webhook_cursor(%s::uuid,%s::bigint)",
                   (event_epoch, stream_sequence))
    return tx.cur.fetchone()[0]


def webhook_authorized(tx, owner_id, project_key, pool_id):
    """Recheck the subscription owner's live permissions immediately before delivery."""
    tx.cur.execute("SELECT api.production_webhook_authorized(%s::text,%s::text,%s::text)",
                   (owner_id, project_key, pool_id))
    return tx.cur.fetchone()[0]


def acquisition_meters(tx, limit=50):
    """One row per eligible physical source, with no arbitrary shared binding."""
    tx.cur.execute("SELECT api.production_acquisition_meters(%s::integer)", (limit,))
    return tx.cur.fetchone()[0]


def rollup_inputs(tx, limit=10):
    """Return typed inputs for the oldest completed UTC hours awaiting publication."""
    tx.cur.execute("SELECT api.production_rollup_inputs(%s::integer)", (limit,))
    rows = tx.cur.fetchone()[0]
    for row in rows:
        for key in ("period_start", "period_end"):
            row[key] = datetime.fromisoformat(row[key])
        for meter in row["meters"]:
            for sample in meter["samples"]:
                sample["observed_at_utc"] = datetime.fromisoformat(sample["observed_at_utc"])
            for item in meter["bindings"] + meter["tariffs"]:
                for key in ("effective_from", "effective_to"):
                    if item[key] is not None:
                        item[key] = datetime.fromisoformat(item[key])
    return rows


def ingest_samples(tx, batch):
    """Ingest a bounded batch (<= 100) of production telemetry sample envelopes."""
    tx.cur.execute("SELECT api.production_ingest_samples(%s::jsonb)", (jsonb(batch),))
    return tx.cur.fetchone()[0]


def prune_telemetry_samples(tx, now=None, limit=1000):
    """Prune expired 30-day raw telemetry samples not held for recovery."""
    tx.cur.execute(
        "SELECT api.production_prune_telemetry_samples(coalesce(%s::timestamptz, clock_timestamp()), %s::integer)",
        (now, limit),
    )
    return tx.cur.fetchone()[0]


def query_telemetry(tx, source=None, from_ts=None, to_ts=None, limit=100, offset=0, source_kind=None):
    """Query scoped raw telemetry samples and ingest loss counters, optionally of one source kind only."""
    if source_kind is not None:
        tx.cur.execute(
            "SELECT ctx.production_telemetry_query(%s::text, %s::timestamptz, %s::timestamptz, %s::integer, "
            "%s::integer, %s::text)",
            (source, from_ts, to_ts, limit, offset, source_kind),
        )
        return tx.cur.fetchone()[0]
    tx.cur.execute(
        "SELECT ctx.production_telemetry_query(%s::text, %s::timestamptz, %s::timestamptz, %s::integer, %s::integer)",
        (source, from_ts, to_ts, limit, offset),
    )
    return tx.cur.fetchone()[0]


def list_meters(tx, project=None):
    """List scoped read-only meters and their time-versioned bindings."""
    tx.cur.execute("SELECT ctx.production_meters_list(%s::text)", (project,))
    return tx.cur.fetchone()[0]


def register_meter(
    tx,
    *,
    owner_id,
    project_key,
    pool_id,
    parent_meter_id,
    name,
    protocol,
    endpoint_ref,
    unit,
    counter_width_bits,
    calibration_revision,
    accuracy_envelope_pct,
    read_only_verified=True,
    enabled=False,
):
    """Register a read-only meter source."""
    tx.cur.execute(
        """
        SELECT api.production_register_meter(
            %s::text, %s::text, %s::text, %s::uuid, %s::text, %s::text, %s::text, %s::text,
            %s::smallint, %s::text, %s::numeric, %s::boolean, %s::boolean
        )
        """,
        (
            owner_id,
            project_key,
            pool_id,
            parent_meter_id,
            name,
            protocol,
            endpoint_ref,
            unit,
            counter_width_bits,
            calibration_revision,
            accuracy_envelope_pct,
            read_only_verified,
            enabled,
        ),
    )
    return tx.cur.fetchone()[0]


def bind_meter(
    tx,
    *,
    meter_id,
    target_kind,
    target_id,
    effective_from,
    effective_to,
    site_evidence,
):
    """Create a non-overlapping time-versioned meter binding."""
    tx.cur.execute(
        "SELECT api.production_bind_meter(%s::uuid,%s::text,%s::text,%s::timestamptz,%s::timestamptz,%s::text)",
        (meter_id, target_kind, target_id, effective_from, effective_to, site_evidence),
    )
    return tx.cur.fetchone()[0]


def create_tariff(
    tx,
    *,
    owner_id,
    project_key,
    name,
    currency,
    iana_timezone,
    effective_from,
    effective_to,
    schedule,
):
    """Create an immutable versioned tariff schedule."""
    tx.cur.execute(
        "SELECT api.production_tariff_create(%s::text,%s::text,%s::text,%s::text,%s::text,%s::timestamptz,%s::timestamptz,%s::jsonb)",
        (owner_id, project_key, name, currency, iana_timezone, effective_from, effective_to, jsonb(schedule)),
    )
    return tx.cur.fetchone()[0]


def commit_energy_intervals(tx, intervals, allocations):
    """Commit energy intervals and conserving allocations."""
    tx.cur.execute(
        "SELECT api.production_commit_energy_intervals(%s::jsonb, %s::jsonb)",
        (jsonb(intervals), jsonb(allocations)),
    )
    return tx.cur.fetchone()[0]


def query_energy_intervals(tx, *, meter_id=None, from_ts=None, to_ts=None, limit=100, offset=0):
    """Query active scoped energy intervals and their allocations."""
    tx.cur.execute(
        "SELECT ctx.production_energy_intervals_query(%s::uuid, %s::timestamptz, %s::timestamptz, %s::integer, %s::integer)",
        (meter_id, from_ts, to_ts, limit, offset),
    )
    return tx.cur.fetchone()[0]


def list_maintenance(tx, printer=None):
    """List scoped maintenance schedules, monotonic counters, and service logs."""
    tx.cur.execute("SELECT ctx.production_maintenance_list(%s::text)", (printer,))
    return tx.cur.fetchone()[0]


def upsert_maintenance_schedule(
    tx,
    *,
    printer_id,
    name,
    trigger_kind,
    interval_value,
    checklist_schema,
    enforce_lock=True,
    active=True,
):
    """Create or update a printer maintenance schedule."""
    tx.cur.execute(
        "SELECT api.production_maintenance_schedule_upsert(%s::text,%s::text,%s::text,%s::numeric,%s::jsonb,%s::boolean,%s::boolean)",
        (printer_id, name, trigger_kind, interval_value, jsonb(checklist_schema), enforce_lock, active),
    )
    return tx.cur.fetchone()[0]


def advance_maintenance_counter(tx, *, printer_id, counter_kind, raw_reading, source, observed_at=None):
    """Advance a monotonic lifetime maintenance counter."""
    tx.cur.execute(
        "SELECT api.production_maintenance_counter_advance(%s::text,%s::text,%s::numeric,%s::text,coalesce(%s::timestamptz, clock_timestamp()))",
        (printer_id, counter_kind, raw_reading, source, observed_at),
    )
    return tx.cur.fetchone()[0]


def evaluate_maintenance(tx, *, now=None, enforce_locks=True):
    """Evaluate due maintenance schedules and optionally apply printer_guard locks."""
    tx.cur.execute(
        "SELECT api.production_maintenance_evaluate(coalesce(%s::timestamptz, clock_timestamp()), %s::boolean)",
        (now, enforce_locks),
    )
    return tx.cur.fetchone()[0]


def complete_maintenance(tx, *, due_id, checklist_result, calibration_ref=None):
    """Record checklist/calibration completion for a due maintenance item."""
    tx.cur.execute(
        "SELECT api.production_maintenance_complete(%s::uuid,%s::jsonb,%s::text)",
        (due_id, jsonb(checklist_result), calibration_ref),
    )
    return tx.cur.fetchone()[0]


def override_maintenance(tx, *, due_id, reason, expires_at):
    """Record a time-bounded reviewed override for a due maintenance item."""
    tx.cur.execute(
        "SELECT api.production_maintenance_override(%s::uuid,%s::text,%s::timestamptz)",
        (due_id, reason, expires_at),
    )
    return tx.cur.fetchone()[0]


def query_reports(tx, *, report_kind=None, from_ts=None, to_ts=None, limit=50, offset=0):
    """Query scoped immutable report rollups."""
    tx.cur.execute(
        "SELECT ctx.production_report_query(%s::text,%s::timestamptz,%s::timestamptz,%s::integer,%s::integer)",
        (report_kind, from_ts, to_ts, limit, offset),
    )
    return tx.cur.fetchone()[0]


def publish_report(
    tx,
    *,
    owner_id,
    project_key,
    scope_digest,
    report_kind,
    period_start,
    period_end,
    iana_timezone,
    currency,
    status,
    predecessor_id,
    calc_version,
    coverage,
    metrics,
    evidence_horizon_ok,
    unavailable_reasons,
    provisional_until,
    reviewer_id=None,
    correction_reason=None,
):
    """Publish a provisional, final, corrected, or unavailable report rollup."""
    tx.cur.execute(
        """
        SELECT api.production_report_publish(
            %s::text, %s::text, %s::text, %s::text, %s::timestamptz, %s::timestamptz,
            %s::text, %s::text, %s::text, %s::uuid, %s::text, %s::jsonb, %s::jsonb,
            %s::boolean, %s::jsonb, %s::timestamptz, %s::text, %s::text
        )
        """,
        (
            owner_id,
            project_key,
            scope_digest,
            report_kind,
            period_start,
            period_end,
            iana_timezone,
            currency,
            status,
            predecessor_id,
            calc_version,
            jsonb(coverage),
            jsonb(metrics),
            evidence_horizon_ok,
            jsonb(unavailable_reasons),
            provisional_until,
            reviewer_id,
            correction_reason,
        ),
    )
    return tx.cur.fetchone()[0]


def create_export(
    tx,
    *,
    owner_id,
    project_key,
    report_kind,
    format,
    filters,
    row_count,
    byte_size,
    metric_version,
    ttl_seconds=900,
):
    """Create a scoped export job audit record."""
    tx.cur.execute(
        """
        SELECT api.production_export_create(
            %s::text, %s::text, %s::text, %s::text, %s::jsonb,
            %s::integer, %s::bigint, %s::text, %s::integer
        )
        """,
        (
            owner_id,
            project_key,
            report_kind,
            format,
            jsonb(filters),
            row_count,
            byte_size,
            metric_version,
            ttl_seconds,
        ),
    )
    return tx.cur.fetchone()[0]


def get_export(tx, export_id):
    """Reauthorize and fetch a scoped export job record."""
    tx.cur.execute("SELECT ctx.production_export_get(%s::uuid)", (export_id,))
    return tx.cur.fetchone()[0]
