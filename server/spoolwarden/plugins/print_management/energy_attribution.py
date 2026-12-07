"""Pure Decimal energy interval attribution, DST-aware tariff splitting, and conservation laws."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from .energy_meter import classify_counter_transition

CALC_VERSION = "stage6-energy-v1"  # Version tag for energy interval & conservation calculations.
QUANT_WH = Decimal("0.000001")  # 6-decimal Wh precision matching numeric(18, 6).
QUANT_SECONDS = Decimal("0.001")  # Millisecond duration precision matching numeric(18, 3).
QUANT_COST = Decimal("0.000001")  # 6-decimal currency precision matching numeric(18, 6).
GAP_MULTIPLIER = Decimal("3")  # Gaps exceeding 3 * nominal_interval_s break attribution.
ALLOWED_BUCKETS = frozenset(
    {
        "preheat",
        "printing",
        "pause",
        "cooldown",
        "idle",
        "off_unknown",
        "shared_infrastructure",
        "unattributed",
    }
)  # Canonical energy allocation buckets.
ALLOWED_ATTRIBUTION_KINDS = frozenset({"measured_direct", "modeled", "unattributed"})  # Attribution kinds.
_QUALITY_SEVERITY = {
    "valid": 0,
    "stale": 1,
    "gap": 2,
    "reset": 3,
    "suspect": 4,
    "unavailable": 5,
}  # Severity ranking for interval quality preservation (higher = worse).


@dataclass(frozen=True)
class EnergySegment:
    """Computed energy interval segment before/after boundary splitting."""

    start_utc: datetime  # Segment start in UTC.
    end_utc: datetime  # Segment end in UTC.
    method: str  # counter_delta, trapezoid_power, unknown_gap, or reset_break.
    source_total_wh: Decimal | None  # Measured Wh total, or None when unmeasurable.
    known_seconds: Decimal  # Known covered duration in seconds.
    gap_seconds: Decimal  # Uncovered gap or reset duration in seconds.
    quality: str  # valid, gap, reset, stale, suspect, or unavailable.
    allow_job_attribution: bool = True  # False when spanning an unknown-state gap.
    start_counter_wh: Decimal | None = None  # Start cumulative counter in Wh.
    end_counter_wh: Decimal | None = None  # End cumulative counter in Wh.
    start_power_w: Decimal | None = None  # Start active power in W.
    end_power_w: Decimal | None = None  # End active power in W.


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def _worse_quality(q_a: str, q_b: str) -> str:
    return q_a if _QUALITY_SEVERITY.get(q_a, 3) >= _QUALITY_SEVERITY.get(q_b, 3) else q_b


def _segment_quality(prev: dict, curr: dict) -> str:
    q0 = prev.get("quality") or "valid"
    q1 = curr.get("quality") or "valid"
    return _worse_quality(q0, q1)


def compute_interval_energy(
    samples: list[dict],
    *,
    nominal_interval_s: Decimal | float | int,
    width_bits: int | None = None,
) -> list[EnergySegment]:
    """Compute energy segments from ordered meter samples using pure Decimal arithmetic.

    Prefers consecutive monotonic counter_delta over trapezoid_power and never sums both.
    Breaks segments on unconfirmed counter resets (reset_break) and gaps > 3 * nominal_interval_s
    (unknown_gap) without zero-filling.
    """
    if len(samples) < 2:
        return []
    nominal = _d(nominal_interval_s)
    if nominal <= Decimal("0"):
        raise ValueError("nominal_interval_s must be positive")
    gap_limit = nominal * GAP_MULTIPLIER

    ordered = sorted(samples, key=lambda s: s["observed_at_utc"])
    segments: list[EnergySegment] = []

    for prev, curr in zip(ordered, ordered[1:]):
        t0 = prev["observed_at_utc"].astimezone(timezone.utc)
        t1 = curr["observed_at_utc"].astimezone(timezone.utc)
        dt_s = _d((t1 - t0).total_seconds()).quantize(QUANT_SECONDS, rounding=ROUND_HALF_UP)
        if dt_s <= Decimal("0"):
            continue

        c0 = _d(prev["counter_wh"]) if prev.get("counter_wh") is not None else None
        c1 = _d(curr["counter_wh"]) if curr.get("counter_wh") is not None else None
        w0 = _d(prev["power_w"]) if prev.get("power_w") is not None else None
        w1 = _d(curr["power_w"]) if curr.get("power_w") is not None else None
        sample_quality = _segment_quality(prev, curr)
        is_valid = sample_quality == "valid"

        if sample_quality == "unavailable":
            segments.append(
                EnergySegment(
                    start_utc=t0,
                    end_utc=t1,
                    method="unknown_gap",
                    source_total_wh=None,
                    known_seconds=Decimal("0").quantize(QUANT_SECONDS),
                    gap_seconds=dt_s,
                    quality="unavailable",
                    allow_job_attribution=False,
                )
            )
            continue

        if c0 is not None and c1 is not None:
            kind, delta = classify_counter_transition(c0, c1, width_bits=width_bits)
            if kind == "reset_break":
                segments.append(
                    EnergySegment(
                        start_utc=t0,
                        end_utc=t1,
                        method="reset_break",
                        source_total_wh=None,
                        known_seconds=Decimal("0").quantize(QUANT_SECONDS),
                        gap_seconds=dt_s,
                        quality="reset",
                        allow_job_attribution=False,
                        start_counter_wh=c0.quantize(QUANT_WH),
                        end_counter_wh=c1.quantize(QUANT_WH),
                    )
                )
                continue

            total_wh = delta.quantize(QUANT_WH, rounding=ROUND_HALF_UP)
            if dt_s > gap_limit:
                # Counter delta across an unknown-state gap: measured source total, unattributed to jobs.
                segments.append(
                    EnergySegment(
                        start_utc=t0,
                        end_utc=t1,
                        method="counter_delta",
                        source_total_wh=total_wh,
                        known_seconds=Decimal("0").quantize(QUANT_SECONDS),
                        gap_seconds=dt_s,
                        quality=_worse_quality(sample_quality, "gap"),
                        allow_job_attribution=False,
                        start_counter_wh=c0.quantize(QUANT_WH),
                        end_counter_wh=c1.quantize(QUANT_WH),
                    )
                )
            else:
                segments.append(
                    EnergySegment(
                        start_utc=t0,
                        end_utc=t1,
                        method="counter_delta",
                        source_total_wh=total_wh,
                        known_seconds=dt_s if is_valid else Decimal("0").quantize(QUANT_SECONDS),
                        gap_seconds=Decimal("0").quantize(QUANT_SECONDS) if is_valid else dt_s,
                        quality=sample_quality,
                        allow_job_attribution=is_valid,
                        start_counter_wh=c0.quantize(QUANT_WH),
                        end_counter_wh=c1.quantize(QUANT_WH),
                    )
                )
            continue

        if dt_s > gap_limit:
            segments.append(
                EnergySegment(
                    start_utc=t0,
                    end_utc=t1,
                    method="unknown_gap",
                    source_total_wh=None,
                    known_seconds=Decimal("0").quantize(QUANT_SECONDS),
                    gap_seconds=dt_s,
                    quality=_worse_quality(sample_quality, "gap"),
                    allow_job_attribution=False,
                )
            )
            continue

        if w0 is not None and w1 is not None:
            wh = (((w0 + w1) / Decimal("2")) * (dt_s / Decimal("3600"))).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
            segments.append(
                EnergySegment(
                    start_utc=t0,
                    end_utc=t1,
                    method="trapezoid_power",
                    source_total_wh=wh,
                    known_seconds=dt_s if is_valid else Decimal("0").quantize(QUANT_SECONDS),
                    gap_seconds=Decimal("0").quantize(QUANT_SECONDS) if is_valid else dt_s,
                    quality=sample_quality,
                    allow_job_attribution=is_valid,
                    start_power_w=w0.quantize(QUANT_WH),
                    end_power_w=w1.quantize(QUANT_WH),
                )
            )
        else:
            segments.append(
                EnergySegment(
                    start_utc=t0,
                    end_utc=t1,
                    method="unknown_gap",
                    source_total_wh=None,
                    known_seconds=Decimal("0").quantize(QUANT_SECONDS),
                    gap_seconds=dt_s,
                    quality="unavailable",
                    allow_job_attribution=False,
                )
            )

    return segments


def split_interval_at_boundaries(
    start_utc: datetime,
    end_utc: datetime,
    iana_timezone: str,
    boundaries_utc: tuple[datetime, ...] | list[datetime] = (),
) -> list[dict]:
    """Split [start_utc, end_utc) at local hour/DST fold boundaries and explicit boundaries.

    Preserves distinct dst_fold=0 and dst_fold=1 segments across DST repeated hours.
    """
    start = start_utc.astimezone(timezone.utc)
    end = end_utc.astimezone(timezone.utc)
    if end <= start:
        raise ValueError("end_utc must be after start_utc")

    tz = ZoneInfo(iana_timezone)
    points: set[datetime] = {start, end}
    for b in boundaries_utc:
        b_utc = b.astimezone(timezone.utc)
        if start < b_utc < end:
            points.add(b_utc)

    # Step in 15-minute (900s) increments so half-/quarter-hour offset zones never miss DST folds.
    step = timedelta(seconds=900)
    next_900 = ((int(start.timestamp()) // 900) + 1) * 900
    cursor = datetime.fromtimestamp(next_900, tz=timezone.utc)
    prev_local = start.astimezone(tz)
    while cursor < end:
        local_c = cursor.astimezone(tz)
        if (
            (local_c.minute == 0 and local_c.second == 0)
            or local_c.fold != prev_local.fold
            or local_c.utcoffset() != prev_local.utcoffset()
        ):
            points.add(cursor)
        prev_local = local_c
        cursor += step

    ordered = sorted(points)
    out: list[dict] = []
    for a, b in zip(ordered, ordered[1:]):
        if b <= a:
            continue
        local_a = a.astimezone(tz)
        out.append(
            {
                "start_utc": a,
                "end_utc": b,
                "local_zone": iana_timezone,
                "dst_fold": local_a.fold,
                "duration_s": _d((b - a).total_seconds()).quantize(QUANT_SECONDS, rounding=ROUND_HALF_UP),
            }
        )
    return out


def allocate_interval_energy(
    source_total_wh: Decimal | None,
    allocations: list[dict],
    *,
    calc_version: str = CALC_VERSION,
    rate_per_kwh: Decimal | None = None,
    currency: str | None = None,
) -> list[dict]:
    """Build conserving energy allocations so measured_direct + modeled + unattributed == source_total_wh."""
    if source_total_wh is None:
        return []
    total = _d(source_total_wh).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
    if total < Decimal("0"):
        raise ValueError("source_total_wh must be non-negative")

    rate = _d(rate_per_kwh).quantize(QUANT_COST, rounding=ROUND_HALF_UP) if rate_per_kwh is not None else None
    if rate is not None and not currency:
        raise ValueError("currency is required when rate_per_kwh is provided")

    out: list[dict] = []
    allocated_sum = Decimal("0").quantize(QUANT_WH)

    for item in allocations:
        bucket = item["bucket"]
        kind = item["attribution_kind"]
        if bucket not in ALLOWED_BUCKETS:
            raise ValueError(f"invalid allocation bucket: {bucket}")
        if kind not in ALLOWED_ATTRIBUTION_KINDS:
            raise ValueError(f"invalid attribution_kind: {kind}")
        wh = _d(item["energy_wh"]).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
        if wh < Decimal("0"):
            raise ValueError("allocation energy_wh must be non-negative")
        allocated_sum += wh
        cost = ((wh / Decimal("1000")) * rate).quantize(QUANT_COST, rounding=ROUND_HALF_UP) if rate is not None else None
        out.append(
            {
                "attempt_id": item.get("attempt_id"),
                "printer_id": item.get("printer_id"),
                "bucket": bucket,
                "attribution_kind": kind,
                "energy_wh": wh,
                "rate_per_kwh": rate,
                "currency": currency,
                "energy_cost": cost,
                "calc_version": calc_version,
                "uncertainty_note": item.get("uncertainty_note"),
            }
        )

    if allocated_sum > total:
        raise ValueError(f"energy conservation violated: allocated {allocated_sum} > source_total_wh {total}")

    residual = (total - allocated_sum).quantize(QUANT_WH, rounding=ROUND_HALF_UP)
    if residual > Decimal("0") or not out:
        cost = (
            ((residual / Decimal("1000")) * rate).quantize(QUANT_COST, rounding=ROUND_HALF_UP)
            if rate is not None
            else None
        )
        out.append(
            {
                "attempt_id": None,
                "printer_id": None,
                "bucket": "unattributed",
                "attribution_kind": "unattributed",
                "energy_wh": residual,
                "rate_per_kwh": rate,
                "currency": currency,
                "energy_cost": cost,
                "calc_version": calc_version,
                "uncertainty_note": "conservation_residual",
            }
        )

    return out


def summarize_conservation(source_total_wh: Decimal | None, allocations: list[dict]) -> dict:
    """Verify exact Decimal conservation across measured_direct, modeled, and unattributed buckets."""
    measured = sum(
        (_d(a["energy_wh"]) for a in allocations if a["attribution_kind"] == "measured_direct"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    modeled = sum(
        (_d(a["energy_wh"]) for a in allocations if a["attribution_kind"] == "modeled"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    unattributed = sum(
        (_d(a["energy_wh"]) for a in allocations if a["attribution_kind"] == "unattributed"),
        Decimal("0"),
    ).quantize(QUANT_WH)
    total_alloc = (measured + modeled + unattributed).quantize(QUANT_WH)
    expected = _d(source_total_wh).quantize(QUANT_WH) if source_total_wh is not None else None
    conserved = expected is None or total_alloc == expected
    return {
        "source_total_wh": expected,
        "measured_direct_wh": measured,
        "modeled_wh": modeled,
        "unattributed_wh": unattributed,
        "conserved": conserved,
    }


def rollup_meter_hierarchy(intervals: list[dict], *, prefer_children: bool = True) -> dict:
    """Aggregate parent/child meter intervals without ever double-counting children into parent."""
    by_meter: dict[str, Decimal] = {}
    children_of: dict[str, set[str]] = {}
    roots: set[str] = set()

    for iv in intervals:
        mid = str(iv["meter_id"])
        parent = str(iv["parent_meter_id"]) if iv.get("parent_meter_id") else None
        wh = _d(iv["source_total_wh"]) if iv.get("source_total_wh") is not None else Decimal("0")
        by_meter[mid] = by_meter.get(mid, Decimal("0")) + wh
        if parent:
            children_of.setdefault(parent, set()).add(mid)
        else:
            roots.add(mid)

    total_wh = Decimal("0")
    residual_wh = Decimal("0")
    counted_meters: list[str] = []

    if not prefer_children:
        for mid in sorted(roots or by_meter.keys()):
            total_wh += by_meter.get(mid, Decimal("0"))
            counted_meters.append(mid)
    else:
        for mid, wh in sorted(by_meter.items()):
            kids = children_of.get(mid)
            if kids:
                # Parent has child meters in this scope: include residual only, never full parent + children.
                kid_sum = sum((by_meter.get(k, Decimal("0")) for k in kids), Decimal("0"))
                if wh > kid_sum:
                    residual_wh += wh - kid_sum
            else:
                total_wh += wh
                counted_meters.append(mid)

    return {
        "total_wh": (total_wh + residual_wh).quantize(QUANT_WH),
        "children_wh": total_wh.quantize(QUANT_WH),
        "parent_residual_wh": residual_wh.quantize(QUANT_WH),
        "counted_meters": counted_meters,
    }
