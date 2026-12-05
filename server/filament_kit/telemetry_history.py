"""Bounded durable telemetry snapshots, for low-rate operational measurements.

Only the Hub process writes these snapshots. Trusted callers must authenticate
and authorize sources before recording; the existing printer/station pollers
supply their own registered identities. High-rate streams need a different
storage implementation. Retention and capacity apply across all sources.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import threading
import time

from . import config, demo, operational_state
from .telemetry import checked_sample

FILE = "telemetry-history.json"
CAPACITY = 10000
RETENTION = 30 * 86400


class TelemetryHistory:
    def __init__(self, registry, *, path: Path | None = None, capacity: int = CAPACITY,
                 retention_seconds: int = RETENTION):
        if not registry.is_sealed or type(capacity) is not int or not 1 <= capacity <= 20000:
            raise ValueError("invalid telemetry history configuration")
        if type(retention_seconds) is not int or not 1 <= retention_seconds <= 90 * 86400:
            raise ValueError("invalid telemetry retention")
        self.registry = registry
        self.path = path
        self.capacity = capacity
        self.retention = retention_seconds
        self._lock = threading.Lock()

    def _path(self) -> Path:
        return self.path if self.path is not None else demo.where(config.paths().state / FILE, FILE)

    def _load(self, path, now):
        raw = operational_state.read(path, {"version": 1, "samples": []})
        if (not isinstance(raw, dict) or raw.get("version") != 1
                or not isinstance(raw.get("samples"), list) or len(raw["samples"]) > 20000):
            raise ValueError("invalid telemetry history")
        out = []
        for row in raw["samples"]:
            if not isinstance(row, dict):
                raise ValueError("invalid telemetry row")
            # Keep disabled definitions out of active reads, but retain valid recent rows.
            at = row.get("at")
            if type(at) not in (int, float) or not 0 <= at <= now + 60:
                raise ValueError("invalid sample timestamp")
            if at > now - self.retention:
                out.append(row)
        return out[-self.capacity:]

    def record_many(self, measurements):
        now = time.time()
        if len(measurements) > 1000:
            raise ValueError("too many telemetry samples")
        rows = [asdict(checked_sample(self.registry, key, source, value, now))
                for key, source, value in measurements]
        if not rows:
            return 0
        with self._lock:
            path = self._path()
            samples = self._load(path, now)
            operational_state.write(path, {"version": 1, "samples": (samples + rows)[-self.capacity:]})
        return len(rows)

    def record(self, metric, source, value):
        return self.record_many([(metric, source, value)])

    def read(self, metric, *, source=None, limit=1000):
        self.registry.get(metric)
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError("invalid telemetry limit")
        with self._lock:
            rows = self._load(self._path(), time.time())
            return tuple(checked_sample(self.registry, metric, row["source"], row["value"], row["at"])
                         for row in [r for r in rows if r.get("metric") == metric
                                     and (source is None or source == r.get("source"))][-limit:])

    def prune(self):
        with self._lock:
            path = self._path()
            rows = self._load(path, time.time())
            operational_state.write(path, {"version": 1, "samples": rows})
