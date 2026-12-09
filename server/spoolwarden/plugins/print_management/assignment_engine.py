"""Pure deterministic Decimal assignment evaluator, scorer, and replay verifier."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import math

_MASS_QUANT = Decimal("0.001")  # Mass precision (0.001 g) per 14-accounting-and-scale.md.
_SCORE_QUANT = Decimal("0.000001")  # Score precision for deterministic comparison and persistence.
_INVERSE_FACTORS = frozenset({
    "predicted_finish",
    "fewer_changes",
    "lower_waste",
    "energy_cost",
    "balanced_utilization",
})  # Factors normalized with inverse min-max (lower raw value = higher score).
_DIRECT_FACTORS = frozenset({
    "material_loaded",
    "qualification_preference",
})  # Factors normalized directly in [0, 1] (higher raw value = higher score).
_DEFAULT_WEIGHTS = {
    "material_loaded": Decimal("30"),
    "predicted_finish": Decimal("25"),
    "fewer_changes": Decimal("15"),
    "lower_waste": Decimal("10"),
    "energy_cost": Decimal("10"),
    "balanced_utilization": Decimal("5"),
    "qualification_preference": Decimal("5"),
}  # Default soft scoring weights.
_MANDATORY_GATE_KEYS = frozenset({
    "qualified_profile",
    "verified_slot_mapping",
    "require_fresh_state",
    "require_readiness_for_start",
})  # Mandatory invariant predicate fields mapped to computed gate booleans.


@dataclass(frozen=True)
class CandidateResult:
    printer_id: str  # Stable printer identifier.
    classification: str  # 'eligible', 'provisional', or 'rejected'.
    free_g: str | None  # Conservative usable free mass in grams (stringified Decimal).
    score: str | None  # Weighted normalized score in [0, 1] for eligible candidates.
    factors: dict[str, str]  # Normalized per-factor contributions.
    start_allowed: bool  # Whether immediate start readiness is satisfied.
    start_hold: str | None  # Start hold reason when eligible/provisional cannot start yet.
    reason: str | None  # Primary rejection or provisional reason code.
    shortfall_g: str | None  # Exact shortfall in grams when material_shortage occurs.
    failed_gates: tuple[str, ...]  # All failed hard-filter gate codes in evaluation order.
    load_plan_id: str | None  # Optional provisional load plan ID.

    def to_dict(self) -> dict:
        return {
            "printer_id": self.printer_id,
            "classification": self.classification,
            "free_g": self.free_g,
            "score": self.score,
            "factors": self.factors,
            "start_allowed": self.start_allowed,
            "start_hold": self.start_hold,
            "reason": self.reason,
            "shortfall_g": self.shortfall_g,
            "failed_gates": list(self.failed_gates),
            "load_plan_id": self.load_plan_id,
        }


@dataclass(frozen=True)
class AssignmentDecision:
    plate_id: str  # Target plate UUID.
    required_mass_g: Decimal  # Buffered required mass rounded up to 0.001 g.
    excluded_factors: tuple[str, ...]  # Optional factors excluded uniformly due to missing data.
    active_weight_sum: Decimal  # Sum of weights for non-excluded scoring factors.
    candidates: tuple[dict, ...]  # Deterministically ordered candidate evaluation dicts.
    recommended_printer_id: str | None  # Top eligible printer_id, or None if none eligible.
    input_snapshot: dict  # Exact input snapshot used for deterministic replay.


def _dec(value, default: Decimal | None = None) -> Decimal | None:
    if value is None or type(value) is bool:
        return default
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default
    return parsed if parsed.is_finite() else default


def compute_required_mass_g(
    raw_mass_g: Decimal | int | float | str,
    *,
    buffer_percent: Decimal | int | float | str = Decimal("10"),
    buffer_g: Decimal | int | float | str = Decimal("10"),
) -> Decimal:
    """Compute buffered required mass in grams rounded upward to 0.001 g."""
    raw = _dec(raw_mass_g)
    pct = _dec(buffer_percent, Decimal("10"))
    min_g = _dec(buffer_g, Decimal("10"))
    if raw is None or raw <= 0 or pct is None or min_g is None:
        raise ValueError("invalid required mass or buffer")
    pct = max(pct, Decimal("10"))
    min_g = max(min_g, Decimal("10"))
    buffered = max(raw * (Decimal("1") + pct / Decimal("100")), raw + min_g)
    return buffered.quantize(_MASS_QUANT, rounding=ROUND_CEILING)


def _extract_channels(snapshot: dict) -> list[dict]:
    plate = snapshot.get("plate") or {}
    job = snapshot.get("job") or {}
    payload = job.get("request_payload") or {}
    plates = payload.get("plates") or []
    source_index = plate.get("source_index")
    for p in plates:
        if p.get("plate_index") == source_index:
            return list(p.get("material_channels") or [])
    return []


def _extract_raw_mass(snapshot: dict) -> Decimal:
    if "required_mass_raw_g" in snapshot:
        val = _dec(snapshot["required_mass_raw_g"])
        if val is not None and val > 0:
            return val
    channels = _extract_channels(snapshot)
    total = Decimal("0")
    for ch in channels:
        pr = _dec(ch.get("estimated_print_g"), Decimal("0"))
        pu = _dec(ch.get("estimated_purge_g"), Decimal("0"))
        total += pr + pu
    if total > 0:
        return total
    raise ValueError("plate snapshot has no positive material mass requirement")


def _spool_free_g(spool: dict) -> Decimal | None:
    stock = spool.get("stock") or {}
    lower = _dec(spool.get("lower_g", stock.get("lower_g")))
    outstanding = _dec(spool.get("outstanding_g"), Decimal("0"))
    if lower is None or outstanding is None:
        return None
    return max(Decimal("0"), lower - outstanding).quantize(_MASS_QUANT, rounding=ROUND_FLOOR)


def _eval_custom_hard_filter(predicate: dict, printer: dict) -> bool:
    field = predicate["field"]
    op = predicate["op"]
    expected = predicate["value"]
    actual = printer.get(field)
    if actual is None:
        return False
    if op == "bool":
        return actual is expected
    if op == "eq":
        return actual == expected
    if op == "ne":
        return actual != expected
    if op == "in":
        return actual in expected
    if op == "not_in":
        return actual not in expected
    left = _dec(actual)
    right = _dec(expected)
    if left is None or right is None:
        return False
    return {"gt": left > right, "gte": left >= right, "lt": left < right, "lte": left <= right}[op]


def _evaluate_hard_gates(
    snapshot: dict,
    printer: dict,
    spools_by_id: dict[str, dict],
    required_mass_g: Decimal,
    custom_filters: list[dict],
    *,
    buffer_percent: Decimal = Decimal("10"),
    buffer_g: Decimal = Decimal("10"),
) -> tuple[str, list[str], Decimal | None, Decimal | None, bool, str | None]:
    """Return (classification, failed_gates, free_g, shortfall_g, start_allowed, start_hold)."""
    failed: list[str] = []
    job = snapshot.get("job") or {}
    plate = snapshot.get("plate") or {}
    authority = snapshot.get("inventory_authority")
    channels = _extract_channels(snapshot)

    if snapshot.get("recovery_hold") or job.get("recovery_held"):
        failed.append("recovery_hold")
    if plate.get("state") != "queued" or job.get("preflight_valid") is not True:
        failed.append("job_ineligible")

    dest = job.get("destination")
    if dest and dest != "hub":
        if printer.get("pool_id") != dest and printer.get("printer_id") != dest:
            failed.append("scope_mismatch")

    qual = printer.get("qualification")
    qualified_ok = isinstance(qual, dict) and qual.get("configuration_digest") == printer.get("config_digest")
    if not isinstance(qual, dict):
        failed.append("profile_unqualified")
    elif qual.get("configuration_digest") != printer.get("config_digest"):
        failed.append("config_drift")

    if printer.get("nozzle_mismatch"):
        failed.append("nozzle_mismatch")
    elif snapshot.get("required_nozzle_mm") is not None:
        if printer.get("nozzle_mm") is None or _dec(printer.get("nozzle_mm")) != _dec(snapshot.get("required_nozzle_mm")):
            failed.append("nozzle_mismatch")

    if printer.get("material_mismatch"):
        failed.append("material_mismatch")
    if printer.get("humidity_unverified"):
        failed.append("humidity_unverified")

    guard = printer.get("guard")
    ready_report_ok = False
    fresh_ok = False
    if not isinstance(guard, dict):
        failed.append("printer_ineligible")
    else:
        if guard.get("maintenance_locked"):
            failed.append("maintenance_locked")
        if guard.get("unsettled_claim"):
            failed.append("printer_busy")
        age_val = guard.get("ready_report_age_s")
        age_dec = _dec(age_val) if age_val is not None else None
        age_stale = "ready_report_age_s" in guard and (age_dec is None or age_dec < 0 or age_dec > Decimal("15"))
        ready_report_ok = guard.get("ready_report") is True and not age_stale
        fresh_ok = not printer.get("state_stale") and guard.get("fresh") is not False and ready_report_ok
        if not fresh_ok:
            failed.append("state_stale")
        if printer.get("unsafe_fault") or printer.get("external_activity"):
            failed.append("printer_ineligible")

    load_reviews = printer.get("load_reviews")
    has_reviews = isinstance(load_reviews, list) and len(load_reviews) > 0
    slot_val = printer.get("slot_verified")
    slot_verified_ok = (slot_val is True) or (slot_val is None and has_reviews)
    if slot_val is None and not has_reviews:
        failed.append("material_unavailable")

    free_g: Decimal | None = None
    shortfall_g: Decimal | None = None
    if not isinstance(authority, dict) or authority.get("verified") is not True:
        failed.append("inventory_uncertain")
    else:
        auth_id = authority.get("authority_id")
        auth_gen = authority.get("generation")
        if has_reviews and channels:
            by_ch: dict[int, list[dict]] = {}
            for lr in load_reviews:
                if isinstance(lr, dict) and lr.get("channel") is not None:
                    by_ch.setdefault(int(lr["channel"]), []).append(lr)
            remaining_free: dict[str, Decimal] = {}
            unique_free: dict[str, Decimal] = {}
            shortage_total = Decimal("0")
            mat_err = False
            inv_err = False
            unavail_err = False
            for ch in sorted(channels, key=lambda c: int(c["channel"])):
                ch_num = int(ch["channel"])
                ch_raw = (_dec(ch.get("estimated_print_g"), Decimal("0")) or Decimal("0")) + (
                    _dec(ch.get("estimated_purge_g"), Decimal("0")) or Decimal("0")
                )
                ch_req = compute_required_mass_g(ch_raw, buffer_percent=buffer_percent, buffer_g=buffer_g)
                ch_mat = ch.get("material")
                ch_col = str(ch.get("color_hex") or "").lstrip("#").upper()
                entries = by_ch.get(ch_num) or []
                if not entries:
                    unavail_err = True
                    continue
                ch_avail = Decimal("0")
                for lr in entries:
                    sid = str(lr.get("spool_id") or "")
                    sp = spools_by_id.get(sid)
                    lr_auth = lr.get("authority_id")
                    lr_gen = lr.get("authority_generation")
                    if lr_auth != auth_id or (auth_gen is not None and lr_gen is not None and int(lr_gen) != int(auth_gen)):
                        inv_err = True
                        continue
                    src = sp if sp is not None else lr
                    if int(src.get("uncertain_count") or 0) > 0:
                        inv_err = True
                        continue
                    sp_stock = src.get("stock") or {}
                    sp_mat = src.get("material", sp_stock.get("material", lr.get("material")))
                    sp_col = str(src.get("color_hex", sp_stock.get("color_hex") or lr.get("color_hex") or "")).lstrip("#").upper()
                    if ch_mat is not None and sp_mat != ch_mat:
                        mat_err = True
                        continue
                    if ch_col and sp_col != ch_col:
                        mat_err = True
                        continue
                    if sid not in remaining_free:
                        sp_free = _spool_free_g(src)
                        if sp_free is None:
                            unavail_err = True
                            continue
                        remaining_free[sid] = sp_free
                        unique_free[sid] = sp_free
                    take = min(remaining_free[sid], max(Decimal("0"), ch_req - ch_avail))
                    remaining_free[sid] -= take
                    ch_avail += take
                if ch_avail < ch_req:
                    shortage_total += ch_req - ch_avail
            if inv_err:
                failed.append("inventory_uncertain")
            if mat_err:
                failed.append("material_mismatch")
            if unavail_err:
                failed.append("material_unavailable")
            if unique_free:
                free_g = sum(unique_free.values(), Decimal("0")).quantize(_MASS_QUANT, rounding=ROUND_FLOOR)
            if shortage_total > 0 and not (inv_err or mat_err or unavail_err):
                shortfall_g = shortage_total.quantize(_MASS_QUANT, rounding=ROUND_CEILING)
                failed.append("material_shortage")
        else:
            mapped_ids = printer.get("mapped_spool_ids")
            if mapped_ids is None and printer.get("spool_id") is not None:
                mapped_ids = [printer["spool_id"]]
            if not mapped_ids:
                # Fall back to single-spool matching if snapshot provides printer-level free_g.
                direct_free = _dec(printer.get("free_g"))
                if direct_free is None:
                    failed.append("material_unavailable")
                else:
                    free_g = direct_free.quantize(_MASS_QUANT, rounding=ROUND_FLOOR)
            else:
                total_free = Decimal("0")
                seen_sids: set[str] = set()
                for sid in mapped_ids:
                    sid_str = str(sid)
                    if sid_str in seen_sids:
                        continue
                    seen_sids.add(sid_str)
                    sp = spools_by_id.get(sid_str)
                    if sp is None:
                        failed.append("material_unavailable")
                        total_free = None
                        break
                    if sp.get("authority_id") is not None and sp.get("authority_id") != auth_id:
                        failed.append("inventory_uncertain")
                        total_free = None
                        break
                    if auth_gen is not None and sp.get("authority_generation") is not None and int(sp.get("authority_generation")) != int(auth_gen):
                        failed.append("inventory_uncertain")
                        total_free = None
                        break
                    if int(sp.get("uncertain_count") or 0) > 0:
                        failed.append("inventory_uncertain")
                        total_free = None
                        break
                    if len(channels) == 1:
                        ch0 = channels[0]
                        sp_stock = sp.get("stock") or {}
                        sp_mat = sp.get("material", sp_stock.get("material"))
                        sp_col = str(sp.get("color_hex", sp_stock.get("color_hex") or "")).lstrip("#").upper()
                        ch_col = str(ch0.get("color_hex") or "").lstrip("#").upper()
                        if (ch0.get("material") is not None and sp_mat != ch0.get("material")) or (ch_col and sp_col != ch_col):
                            failed.append("material_mismatch")
                            total_free = None
                            break
                    sp_free = _spool_free_g(sp)
                    if sp_free is None:
                        failed.append("material_unavailable")
                        total_free = None
                        break
                    total_free += sp_free
                if total_free is not None:
                    free_g = total_free

            if free_g is not None and free_g < required_mass_g:
                shortfall_g = (required_mass_g - free_g).quantize(_MASS_QUANT, rounding=ROUND_CEILING)
                failed.append("material_shortage")

    circuit = printer.get("circuit")
    if not isinstance(circuit, dict) or circuit.get("static_admissible") is not True:
        failed.append("circuit_ineligible")

    ready_ok = (
        isinstance(guard, dict)
        and ready_report_ok
        and guard.get("ready_snapshot") is True
        and guard.get("ready_enrollment") is True
        and printer.get("bed_confirmed", True) is True
    )
    mandatory_flags = {
        "qualified_profile": qualified_ok,
        "verified_slot_mapping": slot_verified_ok,
        "require_fresh_state": fresh_ok,
        "require_readiness_for_start": ready_ok,
    }
    for pred in custom_filters:
        source_obj = mandatory_flags if pred["field"] in _MANDATORY_GATE_KEYS else printer
        if not _eval_custom_hard_filter(pred, source_obj):
            failed.append(f"filter_{pred['field']}")

    if failed:
        return "rejected", failed, free_g, shortfall_g, False, None

    if slot_val is False or (printer.get("load_plan_id") and not slot_verified_ok):
        return "provisional", ["provisional_load_plan"], free_g, None, False, "provisional_load_plan"

    if not ready_ok:
        hold = printer.get("start_hold") or "bed_not_confirmed"
        return "eligible", [], free_g, None, False, hold

    return "eligible", [], free_g, None, True, None


def _extract_factor(printer: dict, factor: str) -> Decimal | None:
    factors = printer.get("factors") or {}
    if factor in factors:
        return _dec(factors[factor])
    if factor == "balanced_utilization" and "active_minutes_7d" in printer:
        return _dec(printer["active_minutes_7d"])
    if factor in printer:
        return _dec(printer[factor])
    return None


def _score_eligible(
    eligible_printers: list[dict],
    weights: dict[str, Decimal],
) -> tuple[dict[str, tuple[Decimal, dict[str, str]]], tuple[str, ...], Decimal]:
    if not eligible_printers:
        return {}, (), Decimal("0")

    excluded: list[str] = []
    active_weights: dict[str, Decimal] = {}
    raw_values: dict[str, dict[str, Decimal]] = {}

    for factor, w in sorted(weights.items()):
        if w <= 0:
            continue
        vals: dict[str, Decimal] = {}
        missing = False
        for pr in eligible_printers:
            v = _extract_factor(pr, factor)
            if v is None:
                missing = True
                break
            vals[pr["printer_id"]] = v
        if missing:
            excluded.append(factor)
        else:
            active_weights[factor] = w
            raw_values[factor] = vals

    weight_sum = sum(active_weights.values(), Decimal("0"))
    normalized: dict[str, dict[str, Decimal]] = {pr["printer_id"]: {} for pr in eligible_printers}

    for factor, vals in raw_values.items():
        lo = min(vals.values())
        hi = max(vals.values())
        for pid, val in vals.items():
            if factor in _DIRECT_FACTORS:
                norm = max(Decimal("0"), min(Decimal("1"), val))
            elif hi == lo:
                norm = Decimal("1")
            else:
                norm = (hi - val) / (hi - lo)
            normalized[pid][factor] = norm

    scores: dict[str, tuple[Decimal, dict[str, str]]] = {}
    for pr in eligible_printers:
        pid = pr["printer_id"]
        if weight_sum == 0:
            total_score = Decimal("0")
        else:
            weighted_sum = sum(active_weights[f] * normalized[pid][f] for f in active_weights)
            total_score = (weighted_sum / weight_sum).quantize(_SCORE_QUANT, rounding=ROUND_CEILING)
        factor_strs = {f: str(normalized[pid][f].quantize(_SCORE_QUANT)) for f in sorted(active_weights)}
        scores[pid] = (total_score, factor_strs)

    return scores, tuple(excluded), weight_sum


def evaluate(plate_snapshot: dict, rule_set: dict | None = None) -> AssignmentDecision:
    """Deterministically evaluate printers for a plate under a validated rule set."""
    definition = (rule_set or {}).get("definition") if isinstance(rule_set, dict) and "definition" in rule_set else (rule_set or {})
    pct = _dec(definition.get("minimum_mass_buffer_percent", definition.get("buffer_percent")), Decimal("10"))
    min_g = _dec(definition.get("minimum_mass_buffer_g", definition.get("buffer_g")), Decimal("10"))
    raw_mass = _extract_factor_or_mass(plate_snapshot)
    channels = _extract_channels(plate_snapshot)
    if channels and "required_mass_raw_g" not in plate_snapshot:
        required_mass_g = sum(
            (
                compute_required_mass_g(
                    (_dec(ch.get("estimated_print_g"), Decimal("0")) or Decimal("0"))
                    + (_dec(ch.get("estimated_purge_g"), Decimal("0")) or Decimal("0")),
                    buffer_percent=pct,
                    buffer_g=min_g,
                )
                for ch in channels
            ),
            Decimal("0"),
        )
    else:
        required_mass_g = compute_required_mass_g(raw_mass, buffer_percent=pct, buffer_g=min_g)

    custom_filters = list(definition.get("hard_filters") or [])
    raw_weights = definition.get("weights")
    if isinstance(raw_weights, dict) and raw_weights:
        weights = {k: _dec(v, Decimal("0")) for k, v in raw_weights.items()}
    else:
        weights = dict(_DEFAULT_WEIGHTS)

    spools_by_id = {str(s["spool_id"]): s for s in (plate_snapshot.get("spools") or []) if "spool_id" in s}
    printers = sorted(plate_snapshot.get("printers") or [], key=lambda p: str(p.get("printer_id", "")))

    pre_results: list[tuple[dict, str, list[str], Decimal | None, Decimal | None, bool, str | None]] = []
    eligible_printers: list[dict] = []
    for pr in printers:
        classification, failed, free_g, shortfall_g, start_allowed, start_hold = _evaluate_hard_gates(
            plate_snapshot,
            pr,
            spools_by_id,
            required_mass_g,
            custom_filters,
            buffer_percent=pct,
            buffer_g=min_g,
        )
        pre_results.append((pr, classification, failed, free_g, shortfall_g, start_allowed, start_hold))
        if classification == "eligible":
            eligible_printers.append(pr)

    scores, excluded_factors, active_weight_sum = _score_eligible(eligible_printers, weights)

    candidates: list[CandidateResult] = []
    for pr, classification, failed, free_g, shortfall_g, start_allowed, start_hold in pre_results:
        pid = str(pr["printer_id"])
        score_val, factor_map = scores.get(pid, (None, {}))
        candidates.append(
            CandidateResult(
                printer_id=pid,
                classification=classification,
                free_g=str(free_g) if free_g is not None else None,
                score=str(score_val) if score_val is not None else None,
                factors=factor_map,
                start_allowed=start_allowed,
                start_hold=start_hold,
                reason=failed[0] if failed else None,
                shortfall_g=str(shortfall_g) if shortfall_g is not None else None,
                failed_gates=tuple(failed),
                load_plan_id=pr.get("load_plan_id") if classification == "provisional" else None,
            )
        )

    rank_order = {"eligible": 0, "provisional": 1, "rejected": 2}
    candidates.sort(
        key=lambda c: (
            rank_order[c.classification],
            -(Decimal(c.score) if c.score is not None else Decimal("-1")),
            c.printer_id,
        )
    )
    recommended = next((c.printer_id for c in candidates if c.classification == "eligible"), None)
    plate_id = str((plate_snapshot.get("plate") or {}).get("plate_id", ""))

    return AssignmentDecision(
        plate_id=plate_id,
        required_mass_g=required_mass_g,
        excluded_factors=excluded_factors,
        active_weight_sum=active_weight_sum,
        candidates=tuple(c.to_dict() for c in candidates),
        recommended_printer_id=recommended,
        input_snapshot=plate_snapshot,
    )


def _extract_factor_or_mass(snapshot: dict) -> Decimal:
    return _extract_raw_mass(snapshot)


def queue_sort_key(plate: dict, *, aging_interval_s: int = 3600, max_priority: int = 100, now_ts: float = 0.0) -> tuple:
    """Compute deterministic queue priority order with bounded aging."""
    base = int(plate.get("priority", 0) or 0)
    enqueued = float(plate.get("enqueued_at_ts", now_ts) or now_ts)
    wait_s = max(0.0, now_ts - enqueued)
    aged = min(max_priority, base + math.floor(wait_s / max(1, aging_interval_s)))
    due_at = plate.get("due_at")
    return (-aged, due_at is None, due_at or "", enqueued, str(plate.get("plate_id", "")))


def replay(decision_record: dict, rule_set: dict | None = None) -> AssignmentDecision:
    """Re-run deterministic evaluation from a stored decision record and assert exact match."""
    replayed = evaluate(decision_record["input_snapshot"], rule_set or decision_record.get("rule_set"))
    if (
        list(replayed.candidates) != list(decision_record["candidates"])
        or list(replayed.excluded_factors) != list(decision_record.get("excluded_factors", []))
        or str(replayed.active_weight_sum) != str(decision_record.get("active_weight_sum"))
        or replayed.recommended_printer_id != decision_record.get("recommended_printer_id")
    ):
        raise AssertionError("assignment decision replay mismatch")
    return replayed
