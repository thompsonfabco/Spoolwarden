"""Bounded operational telemetry, separate from security and activity events.

Declare MetricSpec records on a trusted HubPlugin. Obtain a configured registry
and pass it to a TelemetryBuffer in the owning process. Authorization and
device identity are checked by the module's ingestion surface, never here.
This buffer is deliberately ephemeral; durable history belongs in a separate
storage implementation with explicit retention and access policy.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import re
import threading
import time

from .core.registry import ContributionRegistry


@dataclass(frozen=True)
class MetricSpec:
    key: str  # stable namespaced metric identifier
    unit: str  # canonical unit, not a display label
    minimum: float | None = None  # inclusive lower bound
    maximum: float | None = None  # inclusive upper bound
    analytics: bool = False  # explicit approval for global, source-free monthly aggregates


@dataclass(frozen=True)
class Sample:
    metric: str  # registered metric key
    source: str  # authenticated source identifier supplied by caller
    value: float  # finite canonical-unit measurement
    at: float  # server receipt time in Unix seconds


def build_registry(specs: tuple[MetricSpec, ...] = ()) -> ContributionRegistry[MetricSpec]:
    registry: ContributionRegistry[MetricSpec] = ContributionRegistry()
    for spec in specs:
        if (type(spec) is not MetricSpec or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,95}", spec.key)
                or not re.fullmatch(r"[A-Za-z0-9_%./-]{1,24}", spec.unit)
                or type(spec.analytics) is not bool):
            raise ValueError("invalid metric definition")
        if any(v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                  or not math.isfinite(v)) for v in (spec.minimum, spec.maximum)):
            raise ValueError("invalid metric bound")
        if spec.minimum is not None and spec.maximum is not None and spec.minimum > spec.maximum:
            raise ValueError("reversed metric bounds")
        registry.register(spec.key, spec)
    registry.seal()
    return registry


def configured_registry(cfg: dict | None = None) -> ContributionRegistry[MetricSpec]:
    from .core.plugins import enabled_trusted_plugins

    from . import config

    cfg = config.load() if cfg is None else cfg
    options = cfg.get("telemetry") or {}
    builtins = (MetricSpec("environment.humidity", "%", 0, 100, analytics=True),) if options.get("humidity_history") is True else ()
    return build_registry((*builtins, *(spec for plugin in enabled_trusted_plugins(cfg)
                                        for spec in plugin.telemetry_metrics)))


def checked_sample(registry, metric: str, source: str, value: float, at: float) -> Sample:
    spec = registry.get(metric)
    if not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", source):
        raise ValueError("invalid telemetry source")
    if (type(value) not in (float, int) or abs(value) > 10**100 or not math.isfinite(value)
            or not math.isfinite(at) or at < 0):
        raise ValueError("invalid measurement")
    if ((spec.minimum is not None and value < spec.minimum)
            or (spec.maximum is not None and value > spec.maximum)):
        raise ValueError("measurement outside metric bounds")
    return Sample(metric, source, float(value), at)


class TelemetryBuffer:
    """Thread-safe globally bounded buffer; no per-source allocation."""

    def __init__(self, registry: ContributionRegistry[MetricSpec], *, capacity: int = 10000,
                 retention_seconds: float = 3600):
        if not registry.is_sealed:
            raise ValueError("metric registry must be sealed")
        if type(capacity) is not int or not 1 <= capacity <= 100000:
            raise ValueError("invalid telemetry capacity")
        if (isinstance(retention_seconds, bool) or not isinstance(retention_seconds, (int, float))
                or not math.isfinite(retention_seconds) or not 0 < retention_seconds <= 86400):
            raise ValueError("invalid telemetry retention")
        self._registry = registry  # immutable definitions for this process
        self._retention = retention_seconds  # maximum sample age in seconds
        self._samples: deque[tuple[float, Sample]] = deque(maxlen=capacity)  # global memory bound
        self._lock = threading.Lock()  # serializes append, expiry and snapshot

    def _expire(self, now: float) -> None:
        while self._samples and now - self._samples[0][0] >= self._retention:
            self._samples.popleft()

    def record(self, metric: str, source: str, value: float) -> Sample:
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            sample = checked_sample(self._registry, metric, source, value, time.time())
            self._samples.append((now, sample))
            return sample

    def read(self, metric: str, *, source: str | None = None, limit: int = 1000) -> tuple[Sample, ...]:
        self._registry.get(metric)
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError("invalid telemetry limit")
        with self._lock:
            self._expire(time.monotonic())
            matches = [s for _, s in self._samples if s.metric == metric
                       and (source is None or source == s.source)]
            return tuple(matches[-limit:])
