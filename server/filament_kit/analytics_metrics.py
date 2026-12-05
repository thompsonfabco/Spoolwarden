"""Monthly analytics extension contract.

Declare MonthlyMetric on a trusted HubPlugin, and implement its read callback.
Only aggregates suitable for the existing analytics audience belong here;
restricted data must instead be served by a separately authorized route.
Missing samples are null, never zero. Readers must honor the printer filter.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import math
import re

from .core.registry import ContributionRegistry

# Diagnostics intentionally omit source errors, identifiers and measurement values.
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MonthlyMetric:
    key: str  # stable metric identifier
    unit: str  # canonical unit
    read: Callable[[tuple[str, ...], str | None, float], Mapping[str, float | None]]  # month -> value


def build_registry(specs: tuple[MonthlyMetric, ...] = ()) -> ContributionRegistry[MonthlyMetric]:
    registry: ContributionRegistry[MonthlyMetric] = ContributionRegistry()
    for spec in specs:
        if (type(spec) is not MonthlyMetric or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,95}", spec.key)
                or not re.fullmatch(r"[A-Za-z0-9_%./-]{1,24}", spec.unit)
                or not callable(spec.read)):
            raise ValueError("invalid monthly metric")
        registry.register(spec.key, spec)
    registry.seal()
    return registry


def configured_registry() -> ContributionRegistry[MonthlyMetric]:
    from .core.plugins import enabled_trusted_plugins

    return build_registry(tuple(spec for plugin in enabled_trusted_plugins()
                                for spec in plugin.monthly_metrics))


def collect(registry: ContributionRegistry[MonthlyMetric], months: tuple[str, ...],
            printer: str | None, now: float) -> dict:
    """Return a bounded series for each registered metric, with failure isolation."""
    result = {}
    for spec in registry.values():
        try:
            values = spec.read(months, printer, now)
            if not isinstance(values, Mapping):
                raise TypeError("expected month mapping")
            series = []
            for month in months:
                value = values.get(month)
                if value is not None and (isinstance(value, bool)
                        or not isinstance(value, (int, float)) or not math.isfinite(value)):
                    raise ValueError("invalid metric value")
                series.append({"month": month, "value": value})
            available = True
        except Exception:
            log.warning("monthly metric reader failed: %s", spec.key)
            series = [{"month": month, "value": None} for month in months]
            available = False
        result[spec.key] = {"unit": spec.unit, "available": available, "series": series}
    return result
