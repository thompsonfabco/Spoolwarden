"""Advisory environmental correlation using existing retained telemetry (no duplicate collector)."""
from __future__ import annotations

from datetime import datetime, timezone
import math

PROVENANCE_TAG = "advisory_non_causal"  # Explicit non-causal provenance marker.
DEFAULT_RETENTION_DAYS = 30  # Raw environmental observation retention horizon in days.


def _to_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00") if value.endswith("Z") else value)
    else:
        dt = value
    if dt.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _pearson_or_none(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den_x = math.sqrt(sum((x - mx) ** 2 for x in xs))
    den_y = math.sqrt(sum((y - my) ** 2 for y in ys))
    if den_x == 0.0 or den_y == 0.0:
        return None
    return round(num / (den_x * den_y), 4)


def correlate_environment(
    *,
    attempts: list[dict],
    observations: list[dict],
    allowed_sources: set[str] | frozenset[str] | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> dict:
    """Align existing retained environmental observations with attempt windows.

    Never starts a duplicate collector, never infers missing sensors (stays 'unavailable'),
    and tags all output as advisory / non-causal with zero auto-control or safety claims.
    """
    filtered_obs = []
    for obs in observations:
        src = obs.get("source_id")
        if allowed_sources is not None and src not in allowed_sources:
            continue
        val = obs.get("value")
        if val is None or isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        filtered_obs.append(
            {
                "source_id": src,
                "metric": obs.get("quantity") or obs.get("metric") or "environment",
                "observed_at_utc": _to_utc(obs["observed_at_utc"]),
                "value": float(val),
            }
        )

    if not filtered_obs:
        return {
            "status": "unavailable",
            "reason": "no_authorized_sensor_observations",
            "provenance": PROVENANCE_TAG,
            "advisory_only": True,
            "causal_claim": False,
            "retention_window_days": retention_days,
            "coverage": 0.0,
            "sample_count": 0,
            "cohorts": [],
        }

    by_metric: dict[str, list[tuple[float, float]]] = {}
    matched_attempts = 0
    total_attempts = len(attempts)

    for att in attempts:
        if att.get("started_at") is None or att.get("ended_at") is None:
            continue
        outcome = att.get("outcome_score")
        if outcome is None or isinstance(outcome, bool) or not isinstance(outcome, (int, float)):
            continue
        t_start = _to_utc(att["started_at"])
        t_end = _to_utc(att["ended_at"])
        window_obs = [o for o in filtered_obs if t_start <= o["observed_at_utc"] <= t_end]
        if not window_obs:
            continue
        matched_attempts += 1
        grouped: dict[str, list[float]] = {}
        for o in window_obs:
            grouped.setdefault(o["metric"], []).append(o["value"])
        for metric, vals in grouped.items():
            by_metric.setdefault(metric, []).append((sum(vals) / len(vals), float(outcome)))

    if not by_metric:
        return {
            "status": "unavailable",
            "reason": "no_aligned_attempt_observations",
            "provenance": PROVENANCE_TAG,
            "advisory_only": True,
            "causal_claim": False,
            "retention_window_days": retention_days,
            "coverage": 0.0,
            "sample_count": len(filtered_obs),
            "cohorts": [],
        }

    cohorts = []
    for metric, pairs in sorted(by_metric.items()):
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        corr = _pearson_or_none(xs, ys)
        cohorts.append(
            {
                "metric": metric,
                "paired_attempts": len(pairs),
                "correlation": corr,
                "status": "ok" if corr is not None else "insufficient_variance",
            }
        )

    coverage = round(matched_attempts / total_attempts, 4) if total_attempts > 0 else 0.0
    return {
        "status": "ok",
        "provenance": PROVENANCE_TAG,
        "advisory_only": True,
        "causal_claim": False,
        "retention_window_days": retention_days,
        "coverage": coverage,
        "sample_count": len(filtered_obs),
        "cohorts": cohorts,
    }
