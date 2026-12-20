"""Bounded, gap-aware evaluation of authorized observations and inventory movement evidence."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from itertools import pairwise

from ...iso_time import parse_utc
from . import contact, policies


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def _point(stamp):
    parsed = parse_utc(stamp)
    return parsed.timestamp() if parsed else None


def _drying_spans(records, end):
    # Only a session with no end is still running: one whose end cannot be read must not hide what came after it.
    return [(r["dryer_location"], _point(r["started_at"]), _point(r.get("ended_at")) or end)
            for r in records if r.get("dryer_location") and _point(r.get("started_at")) is not None
            and (not r.get("ended_at") or _point(r["ended_at"]) is not None)]


def evaluate(samples, thresholds, material, variant, start, end, *, movements=None, opened=None, drying=(), contacts=()):
    """Integrate only intervals bracketed by coherent observations from a single qualified binding."""
    window = end - start
    if not 0 < window <= 30 * 86400:
        raise ValueError("Choose a positive window of at most 30 days")
    moves = sorted((float(t), loc) for t, loc in (movements or []) if t is not None and isinstance(loc, str))
    bounds = {start, end}
    for t in [*(_point(r["effective_at"]) for r in thresholds), *(t for t, _ in moves), opened]:
        if t is not None and start < t < end:
            bounds.add(t)
    bounds = sorted(bounds)
    move_times = [t for t, _ in moves]
    positions = sorted((s for s in samples if s.get("observed_at_estimate") is not None),
                       key=lambda s: (s["observed_at_estimate"], s["sequence"]))
    intervals = []
    doors = []
    dryer = _drying_spans(drying, end)
    series = defaultdict(list)
    for row in positions:
        series[row["receiver"]].append(row)
    timestamps = {device: [row["observed_at_estimate"] for row in stream] for device, stream in series.items()}
    for left, right in (pair for stream in series.values() for pair in pairwise(stream)):
        lo, hi = left["observed_at_estimate"], right["observed_at_estimate"]
        if hi <= start or lo >= end or hi <= lo or left["quality"] != "valid" or right["quality"] != "valid":
            continue
        if (left["receiver"], left["epoch"], left["binding_revision"], left["location"]) != (
                right["receiver"], right["epoch"], right["binding_revision"], right["location"]):
            continue
        first, last = max(lo, start), min(hi, end)
        breaks = [first, *bounds[bisect_right(bounds, first):bisect_left(bounds, last)], last]
        for a, b in zip(breaks, breaks[1:]):
            spec = policies.threshold_at(thresholds, material, variant, _iso(a))
            if not spec or not spec.get("max_gap_s") or hi - lo > spec["max_gap_s"]:
                continue
            place = left["location"]
            if movements is not None:
                index = bisect_right(move_times, a) - 1
                known = moves[index][1] if index >= 0 else None
                if opened is None or a < opened or known != place:
                    continue
            intervals.append((a, b, left, right, spec))
        # A two-point slope is indicative; it never proves a physical opening.
        spec = policies.threshold_at(thresholds, material, variant, _iso(hi))
        if spec and spec.get("door_rise_per_min") and hi - lo <= spec.get("max_gap_s", 0) and start <= hi <= end:
            stream = series[left["receiver"]]
            index = bisect_left(timestamps[left["receiver"]], hi - spec["door_baseline_s"])
            previous = stream[index:bisect_left(timestamps[left["receiver"]], hi)]
            if not previous or any(r["quality"] != "valid" or r["binding_revision"] != right["binding_revision"]
                                   or r["epoch"] != right["epoch"] for r in previous):
                continue
            if any(y["observed_at_estimate"] - x["observed_at_estimate"] > spec["max_gap_s"] for x, y in pairwise(previous)):
                continue
            before = previous[0]
            rise = (right["humidity_pct"] - before["humidity_pct"]) * 60 / (hi - before["observed_at_estimate"])
            cooled = (right.get("temperature_c") is not None and before.get("temperature_c") is not None
                      and right["temperature_c"] < before["temperature_c"])
            if rise >= spec["door_rise_per_min"] and not any(place == right["location"] and a <= hi <= b for place, a, b in dryer):
                doors.append({"at": _iso(hi), "location": right["location"], "status": "possible_opening", "interval": (lo, hi),
                              "confidence": "rh_and_temperature" if cooled else "rh_only", "rh_rate_per_min": round(rise, 3)})

    def belongs(place, at):
        if movements is None:
            return True
        index = bisect_right(move_times, at) - 1
        return opened is not None and opened <= at and index >= 0 and moves[index][1] == place

    doors = contact.merge(doors, contacts, start, end, belongs, _iso)

    # Two qualified sensors claiming the same spool/location do not double count it.
    starts, ends = defaultdict(list), defaultdict(list)
    for i, interval in enumerate(intervals):
        starts[interval[0]].append(i)
        ends[interval[1]].append(i)
    boundaries = sorted(starts.keys() | ends.keys())
    candidates = set()
    unique = []
    for a, b in pairwise(boundaries):
        candidates.difference_update(ends[a])
        candidates.update(starts[a])
        if len(candidates) == 1:
            _, _, left, right, spec = intervals[next(iter(candidates))]
            unique.append((a, b, left, right, spec))
    excursions, gaps, revisions = [], [], set()
    active = None
    covered = 0.0
    high = 0.0
    prior_end = start
    band_totals = defaultdict(float)
    band_gaps = []
    last_band_end = start
    for a, b, left, right, policy in unique:
        rh, location = left["humidity_pct"], left["location"]
        temp = left.get("temperature_c")
        if (policy.get("min_temp_c") is not None and policy.get("max_temp_c") is not None
                and temp is not None and right.get("temperature_c") is not None):
            if a > last_band_end:
                band_gaps.append({"from": _iso(last_band_end), "to": _iso(a)})
            rh_band = "low" if rh <= policy["clear_rh"] else "high" if rh >= policy["warn_rh"] else "middle"
            temp_band = "low" if temp < policy["min_temp_c"] else "high" if temp > policy["max_temp_c"] else "middle"
            key = (policy["revision"], left["receiver"], left["binding_revision"], left["epoch"], location, rh_band, temp_band)
            band_totals[key] += b - a
            last_band_end = b
        if a > prior_end:
            gaps.append({"from": _iso(prior_end), "to": _iso(a)})
        if active and (a != prior_end or active["revision"] != policy["revision"] or active["location"] != location):
            active = None
        if active and rh <= policy["clear_rh"]:
            active = None
        if active is None and rh >= policy["warn_rh"]:
            active = {"location": location, "from": _iso(a), "until": _iso(a), "seconds": 0, "max_rh": rh,
                      "revision": policy["revision"], "sustained": False}
            excursions.append(active)
        if active:
            active.update(until=_iso(b), seconds=active["seconds"] + b - a, max_rh=max(active["max_rh"], rh))
            active["sustained"] = active["seconds"] >= policy["sustained_s"]
            high += b - a
        covered += b - a
        revisions.add(policy["revision"])
        prior_end = b
    if prior_end < end:
        gaps.append({"from": _iso(prior_end), "to": _iso(end)})
    if last_band_end < end:
        band_gaps.append({"from": _iso(last_band_end), "to": _iso(end)})
    bands = [{"revision": rev, "receiver": device, "binding_revision": binding, "epoch": epoch,
              "location": loc, "rh_band": rh, "temp_band": temp, "seconds": round(seconds, 3)}
             for (rev, device, binding, epoch, loc, rh, temp), seconds in band_totals.items()]
    policy = policies.threshold_at(thresholds, material, variant, _iso(end))
    coverage = min(100, 100 * covered / window)
    current_place = moves[-1][1] if moves else None
    latest = next((row for row in reversed(positions) if row["observed_at_estimate"] <= end
                   and (movements is None or row["location"] == current_place)), None)
    fresh = bool(policy and latest and latest["quality"] == "valid" and covered
                 and 0 <= end - latest["observed_at_estimate"] <= policy.get("max_gap_s", 0)
                 and end - prior_end <= policy.get("max_gap_s", 0))
    score = None
    if fresh and covered and coverage >= policy.get("min_coverage_pct", 100):
        score = round(100 * (covered - high) / window, 1)
    return {"algorithm": 1, "from": _iso(start), "to": _iso(end), "observed_seconds": round(covered, 3),
            "above_seconds": round(high, 3), "unknown_seconds": round(window - covered, 3),
            "coverage_pct": round(coverage, 2), "score": score, "fresh": fresh, "policy_revisions": sorted(revisions),
            "band_exposure": bands, "band_unknown_seconds": round(window - sum(band_totals.values()), 3),
            "band_gaps": band_gaps, "gaps": gaps, "excursions": excursions, "door_events": doors}
