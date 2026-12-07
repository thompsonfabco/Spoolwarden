"""Versioned production analytics rollups from 13-month retained authoritative evidence."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json

from .energy_attribution import QUANT_COST, QUANT_WH

CALC_VERSION = "stage6-rollup-v1"  # Version tag for production analytics rollups.
PROVISIONAL_WINDOW_DAYS = 7  # Days after period_end during which rollups remain provisional.
RAW_RETENTION_DAYS = 30  # Raw telemetry sample retention horizon in days.


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def compute_scope_digest(scope: dict) -> str:
    """Compute a deterministic 64-hex-char digest for a report filter scope."""
    canonical = json.dumps(scope, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_report_rollup(
    *,
    owner_id: str,
    project_key: str,
    scope: dict,
    report_kind: str,
    period_start: datetime,
    period_end: datetime,
    iana_timezone: str,
    attempts: list[dict],
    inspections: list[dict],
    usage_inputs: list[dict],
    cost_snapshots: dict[str, dict],
    energy_intervals: list[dict] = (),
    energy_allocations: list[dict] = (),
    maintenance_events: list[dict] = (),
    scheduled_available_s: Decimal | float | int = 0,
    now: datetime | None = None,
    raw_available: bool = True,
    requested_raw_dependent_correction: bool = False,
    prior_rollup: dict | None = None,
    reviewer_id: str | None = None,
    correction_reason: str | None = None,
) -> dict:
    """Compute a scoped production rollup strictly from retained authoritative evidence.

    Never falls back to live inventory prices. Returns 'N/A' for per-good-unit metrics when
    accepted_units == 0, and None / 'incomplete' when price or currency is missing (never 0).
    """
    p_start = period_start.astimezone(timezone.utc)
    p_end = period_end.astimezone(timezone.utc)
    if p_end <= p_start:
        raise ValueError("period_end must be after period_start")

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    provisional_until = p_end + timedelta(days=PROVISIONAL_WINDOW_DAYS)
    scope_digest = compute_scope_digest(scope)

    # Beyond 30-day raw expiry: raw-dependent corrections cannot fabricate history.
    raw_expired = now_utc > (p_end + timedelta(days=RAW_RETENTION_DAYS))
    if requested_raw_dependent_correction and (raw_expired or not raw_available):
        return {
            "owner_id": owner_id,
            "project_key": project_key,
            "scope_digest": scope_digest,
            "report_kind": report_kind,
            "period_start": p_start,
            "period_end": p_end,
            "iana_timezone": iana_timezone,
            "currency": prior_rollup.get("currency") if prior_rollup else None,
            "status": "calculation_unavailable",
            "predecessor_id": prior_rollup.get("rollup_id") if prior_rollup else None,
            "prior_version_preserved": prior_rollup.get("version") if prior_rollup else None,
            "calc_version": CALC_VERSION,
            "coverage": prior_rollup.get("coverage", {}) if prior_rollup else {},
            "metrics": prior_rollup.get("metrics", {}) if prior_rollup else {},
            "evidence_horizon_ok": False,
            "unavailable_reasons": ["raw_telemetry_expired"],
            "provisional_until": provisional_until,
            "reviewer_id": reviewer_id,
            "correction_reason": correction_reason,
        }

    # 1. Throughput, Yield, Queue Wait, Deadline Reliability
    completed_attempts = sum(1 for a in attempts if a.get("state") in ("completed", "accepted", "rejected", "failed"))
    accepted_units = sum(int(i.get("accepted", 0)) for i in inspections)
    rejected_units = sum(int(i.get("rejected", 0)) for i in inspections)
    total_inspected = accepted_units + rejected_units
    pending_qa = sum(1 for a in attempts if a.get("state") == "quality_review")

    first_pass_accepted = sum(int(i.get("accepted", 0)) for i in inspections if not i.get("is_rework", False))
    first_pass_inspected = sum(
        int(i.get("accepted", 0)) + int(i.get("rejected", 0))
        for i in inspections
        if not i.get("is_rework", False)
    )

    success_rate = (
        str((_d(accepted_units) / _d(total_inspected)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        if total_inspected > 0
        else None
    )
    first_pass_yield = (
        str((_d(first_pass_accepted) / _d(first_pass_inspected)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        if first_pass_inspected > 0
        else None
    )

    wait_values = [_d(a["queue_wait_s"]) for a in attempts if a.get("queue_wait_s") is not None]
    avg_queue_wait_s = (
        str((sum(wait_values, Decimal("0")) / _d(len(wait_values))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if wait_values
        else None
    )

    deadline_attempts = [a for a in attempts if a.get("due_at") is not None]
    on_time_count = 0
    for a in deadline_attempts:
        due = a["due_at"]
        ended = a.get("ended_at")
        if ended is not None and ended <= due:
            on_time_count += 1
        elif ended is None and now_utc <= due:
            on_time_count += 1
    deadline_reliability = (
        str((_d(on_time_count) / _d(len(deadline_attempts))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        if deadline_attempts
        else None
    )

    # 2. Utilization (known_active / scheduled_available; unknown & maintenance visible)
    known_active_s = sum((_d(a.get("active_s", 0)) for a in attempts), Decimal("0"))
    maintenance_s = sum((_d(m.get("duration_s", 0)) for m in maintenance_events), Decimal("0"))
    sched_s = _d(scheduled_available_s)
    unknown_s = max(Decimal("0"), sched_s - known_active_s - maintenance_s)
    utilization = (
        str((known_active_s / sched_s).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        if sched_s > Decimal("0")
        else None
    )

    # 3. Material efficiency & Cost from frozen cost_basis_snapshot ONLY (never live inventory)
    total_used_g = Decimal("0")
    accepted_material_g = Decimal("0")
    material_cost_by_currency: dict[str, Decimal] = {}
    missing_cost_reasons: list[str] = []

    for u in usage_inputs:
        grams = _d(u.get("grams", 0))
        total_used_g += grams
        if u.get("accepted", False):
            accepted_material_g += grams
        snap_id = str(u.get("cost_basis_id") or u.get("attempt_id") or "")
        snap = cost_snapshots.get(snap_id)
        if not snap or snap.get("price_per_g") is None or not snap.get("currency"):
            reason = (snap or {}).get("missing_reason") or "missing_cost_basis_snapshot"
            missing_cost_reasons.append(reason)
        else:
            ccy = snap["currency"]
            cost = (grams * _d(snap["price_per_g"])).quantize(QUANT_COST, rounding=ROUND_HALF_UP)
            material_cost_by_currency[ccy] = material_cost_by_currency.get(ccy, Decimal("0")) + cost

    material_efficiency = (
        str((accepted_material_g / total_used_g).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        if total_used_g > Decimal("0")
        else None
    )

    # 4. Energy attribution breakdown (measured_direct vs modeled) & energy cost
    measured_wh = sum(
        (_d(a["energy_wh"]) for a in energy_allocations if a.get("attribution_kind") == "measured_direct"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    modeled_wh = sum(
        (_d(a["energy_wh"]) for a in energy_allocations if a.get("attribution_kind") == "modeled"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    unattributed_wh = sum(
        (_d(a["energy_wh"]) for a in energy_allocations if a.get("attribution_kind") == "unattributed"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    interval_total_wh = sum(
        (_d(iv["source_total_wh"]) for iv in energy_intervals if iv.get("source_total_wh") is not None),
        Decimal("0"),
    ).quantize(QUANT_WH)
    alloc_total_wh = (measured_wh + modeled_wh + unattributed_wh).quantize(QUANT_WH)
    source_total_wh = (
        interval_total_wh
        if any(iv.get("source_total_wh") is not None for iv in energy_intervals)
        else alloc_total_wh
    )

    energy_cost_by_currency: dict[str, Decimal] = {}
    for a in energy_allocations:
        if a.get("energy_cost") is None:
            missing_cost_reasons.append("missing_energy_cost")
        elif a.get("currency"):
            ccy = a["currency"]
            energy_cost_by_currency[ccy] = energy_cost_by_currency.get(ccy, Decimal("0")) + _d(a["energy_cost"])
        else:
            missing_cost_reasons.append("missing_energy_currency")

    # 5. Single-currency enforcement (no implicit FX)
    all_currencies = set(material_cost_by_currency.keys()) | set(energy_cost_by_currency.keys())
    if missing_cost_reasons:
        report_currency = next(iter(all_currencies)) if len(all_currencies) == 1 else None
        material_cost_val = None
        cost_status = "incomplete"
    elif len(all_currencies) > 1:
        report_currency = None
        material_cost_val = None
        cost_status = "unavailable"
        missing_cost_reasons.append("mixed_currencies")
    elif len(all_currencies) == 1:
        report_currency = next(iter(all_currencies))
        material_cost_val = str(material_cost_by_currency.get(report_currency, Decimal("0")).quantize(QUANT_COST))
        cost_status = "complete"
    else:
        report_currency = None
        material_cost_val = None
        cost_status = "unavailable"
        missing_cost_reasons.append("no_currency")

    # Cost per good unit & Energy per good unit
    if accepted_units == 0:
        cost_per_good_unit = "N/A"
        energy_measured_per_good_unit_wh = "N/A"
        energy_modeled_per_good_unit_wh = "N/A"
    else:
        if cost_status == "complete" and report_currency is not None:
            total_cost = _d(material_cost_val) + energy_cost_by_currency.get(report_currency, Decimal("0"))
            cost_per_good_unit = str((total_cost / _d(accepted_units)).quantize(QUANT_COST, rounding=ROUND_HALF_UP))
        else:
            cost_per_good_unit = None
        energy_measured_per_good_unit_wh = str(
            (measured_wh / _d(accepted_units)).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
        )
        energy_modeled_per_good_unit_wh = str(
            (modeled_wh / _d(accepted_units)).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
        )

    # 6. Coverage & lifecycle status (provisional -> final -> corrected)
    known_iv_s = sum((_d(iv.get("known_seconds", 0)) for iv in energy_intervals), Decimal("0"))
    gap_iv_s = sum((_d(iv.get("gap_seconds", 0)) for iv in energy_intervals), Decimal("0"))
    total_iv_s = known_iv_s + gap_iv_s
    energy_coverage_pct = (
        str((known_iv_s / total_iv_s * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if total_iv_s > Decimal("0")
        else None
    )

    if prior_rollup is not None and prior_rollup.get("status") in ("final", "corrected"):
        status = "corrected"
        predecessor_id = prior_rollup.get("rollup_id")
    elif now_utc <= provisional_until:
        status = "provisional"
        predecessor_id = prior_rollup.get("rollup_id") if prior_rollup else None
    else:
        status = "final"
        predecessor_id = prior_rollup.get("rollup_id") if prior_rollup else None

    return {
        "owner_id": owner_id,
        "project_key": project_key,
        "scope_digest": scope_digest,
        "report_kind": report_kind,
        "period_start": p_start,
        "period_end": p_end,
        "iana_timezone": iana_timezone,
        "currency": report_currency,
        "status": status,
        "predecessor_id": predecessor_id,
        "calc_version": CALC_VERSION,
        "coverage": {
            "energy_known_seconds": str(known_iv_s),
            "energy_gap_seconds": str(gap_iv_s),
            "energy_coverage_pct": energy_coverage_pct,
            "raw_available": raw_available,
        },
        "metrics": {
            "accepted_units": accepted_units,
            "rejected_units": rejected_units,
            "completed_attempts": completed_attempts,
            "pending_qa": pending_qa,
            "success_rate": success_rate,
            "first_pass_yield": first_pass_yield,
            "utilization": utilization,
            "known_active_s": str(known_active_s),
            "maintenance_s": str(maintenance_s),
            "unknown_s": str(unknown_s),
            "avg_queue_wait_s": avg_queue_wait_s,
            "deadline_reliability": deadline_reliability,
            "material_efficiency": material_efficiency,
            "material_cost": material_cost_val,
            "cost_status": cost_status,
            "cost_per_good_unit": cost_per_good_unit,
            "source_total_wh": str(source_total_wh),
            "measured_energy_wh": str(measured_wh),
            "modeled_energy_wh": str(modeled_wh),
            "unattributed_energy_wh": str(unattributed_wh),
            "energy_measured_per_good_unit_wh": energy_measured_per_good_unit_wh,
            "energy_modeled_per_good_unit_wh": energy_modeled_per_good_unit_wh,
            "currency_breakdown": {
                "material": {k: str(v) for k, v in material_cost_by_currency.items()},
                "energy": {k: str(v) for k, v in energy_cost_by_currency.items()},
            },
        },
        "evidence_horizon_ok": True,
        "unavailable_reasons": sorted(set(missing_cost_reasons)),
        "provisional_until": provisional_until,
        "reviewer_id": reviewer_id,
        "correction_reason": correction_reason,
    }


def public_monthly_metric(rollups: list[dict], months: tuple[str, ...]) -> dict[str, float | None]:
    """Build a public-safe MonthlyMetric mapping (AT-078).

    Exposes ONLY non-sensitive aggregate accepted unit counts per month: zero owner IDs,
    job IDs, printer IDs, or cost/energy values, and missing months remain None (never 0).
    """
    totals: dict[str, int] = {}
    for r in rollups:
        period_start = r.get("period_start")
        if isinstance(period_start, datetime):
            month_key = period_start.strftime("%Y-%m")
        elif isinstance(period_start, str) and len(period_start) >= 7:
            month_key = period_start[:7]
        else:
            continue
        metrics = r.get("metrics") or {}
        accepted = metrics.get("accepted_units")
        if isinstance(accepted, int) and not isinstance(accepted, bool):
            totals[month_key] = totals.get(month_key, 0) + accepted

    return {m: (float(totals[m]) if m in totals else None) for m in months}
