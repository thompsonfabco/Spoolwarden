"""Opt-in station measurement ingress. No authorization is inferred from device kind.

A trusted enabled feature owns the policy and the metric. A policy is an
explicit administrator-configured allowlist of paired station IDs, resolved
on each request by the owning module. The caller cannot select source IDs,
timestamps, endpoints or credentials. Only native paired station tokens reach
this service through the station API guard.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
import threading
import time
import re

from . import config, demo
from .core.plugins import enabled_trusted_plugins

MAX_METRICS = 16
MAX_DEVICES = 256
PER_DEVICE_SECONDS = 10.0
GLOBAL_SECONDS = 0.5


class IngressDenied(Exception):
    """No explicit policy permits this measurement."""


class IngressConflict(ValueError):
    """The report does not match the enrolled sensor; `code` is the stable public reason."""

    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.code = code  # Stable error code the station route answers with (409).


class IngressLimited(Exception):
    """The bounded shared ingestion budget is exhausted."""


@dataclass(frozen=True)
class StationPolicy:
    metric: str
    allowed_devices: Callable[[dict], tuple[str, ...]]


def policies(cfg):
    result = {}
    for plugin in enabled_trusted_plugins(cfg):
        owned = {spec.key for spec in plugin.telemetry_metrics}
        for policy in plugin.station_telemetry:
            if (type(policy) is not StationPolicy or policy.metric not in owned
                    or not isinstance(policy.metric, str)
                    or not policy.metric.startswith(plugin.meta.name + ".")
                    or policy.metric in result or not callable(policy.allowed_devices)):
                raise ValueError("invalid station telemetry policy")
            result[policy.metric] = policy
    return result


class StationIngress:
    """Bounded receipt rate; one station sample per metric per request."""

    def __init__(self, history, *, clock=time.monotonic):
        self.history = history
        self.clock = clock
        self.lock = threading.Lock()
        self.last = {}
        self.global_last = None

    def record(self, device, body):
        if demo.is_on():
            raise IngressDenied()
        if not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", device):
            raise IngressDenied()
        if isinstance(body, dict) and set(body) == {"environment_contact"}:
            from .plugins.environment_monitoring import contact
            from .plugins.environment_monitoring.observations import station_enrollment
            if station_enrollment(device) is None:
                raise IngressDenied()
            with self.lock:
                self._charge(device)
                return contact.ingest(device, body["environment_contact"], self.history)
        if isinstance(body, dict) and set(body) == {"environment_battery"}:
            from .plugins.environment_monitoring import battery
            from .plugins.environment_monitoring.observations import station_enrollment
            if station_enrollment(device) is None:
                raise IngressDenied()
            with self.lock:
                self._charge(device)
                return battery.ingest(device, body["environment_battery"])
        if isinstance(body, dict) and set(body) == {"environment_observation"}:
            from .plugins.environment_monitoring.observations import ingest, station_enrollment
            if station_enrollment(device) is None:
                raise IngressDenied()
            with self.lock:
                self._charge(device)
                return ingest(device, body["environment_observation"], self.history)
        if not isinstance(body, dict) or set(body) != {"measurements"}:
            raise ValueError("invalid sample batch")
        rows = body["measurements"]
        if not isinstance(rows, dict) or not 1 <= len(rows) <= MAX_METRICS:
            raise ValueError("invalid sample batch")
        cfg = config.load()
        allowed = policies(cfg)
        samples = []
        for metric, value in rows.items():
            policy = allowed.get(metric)
            if policy is None:
                raise IngressDenied()
            devices = policy.allowed_devices(cfg)
            if (not isinstance(devices, (tuple, list)) or len(devices) > MAX_DEVICES
                    or device not in devices):
                raise IngressDenied()
            samples.append((metric, "station:" + device, value))
        with self.lock:
            self._charge(device)
            if demo.is_on():
                raise IngressDenied()
            return self.history.record_many(samples, real_only=True)

    def _charge(self, device):
        now = self.clock()
        self.last = {key: when for key, when in self.last.items()
                     if now - when < PER_DEVICE_SECONDS}
        if (device in self.last or len(self.last) >= MAX_DEVICES
                or (self.global_last is not None and now - self.global_last < GLOBAL_SECONDS)):
            raise IngressLimited()
        # Charge before the write so invalid data or storage errors cannot
        # be used to force repeated expensive state reads.
        self.last[device] = self.global_last = now
