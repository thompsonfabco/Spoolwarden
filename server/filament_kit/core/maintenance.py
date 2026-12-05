"""Trusted feature maintenance and public-safe health checks.

Register tasks and checks on an enabled built-in HubPlugin. The Hub watcher
runs maintenance serially, at most once per cadence; the owning feature must
provide bounded callbacks, safe retries, and its own authorization where
needed. Neither this registry nor a task's name confers privileged access.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import re
import threading
import time

from .. import config, demo
from .registry import ContributionRegistry

log = logging.getLogger(__name__)
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,95}")
_MIN_INTERVAL = 300
_MAX_INTERVAL = 7 * 86400
_MAX_CONTRIBUTIONS = 128


@dataclass(frozen=True)
class MaintenanceTask:
    key: str  # module-owned stable identifier
    interval_seconds: int
    run: Callable[[], None]  # bounded, idempotent maintenance; not a rule executor


@dataclass(frozen=True)
class HealthCheck:
    key: str
    label: str  # static public-safe label; no URLs, secrets or resource identifiers
    group: str  # existing Overview group
    check: Callable[[], bool]  # side-effect-free bounded check


def _owned(key, plugin):
    return isinstance(key, str) and bool(_KEY.fullmatch(key)) and key.startswith(plugin.meta.name + ".")


def configured_tasks(cfg):
    from .plugins import enabled_trusted_plugins

    registry = ContributionRegistry()
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.maintenance_tasks:
            if (type(spec) is not MaintenanceTask or not _owned(spec.key, plugin)
                    or type(spec.interval_seconds) is not int
                    or not _MIN_INTERVAL <= spec.interval_seconds <= _MAX_INTERVAL
                    or not callable(spec.run)):
                raise ValueError("invalid module maintenance task")
            registry.register(spec.key, spec)
    if len(registry.keys()) > _MAX_CONTRIBUTIONS:
        raise ValueError("too many module maintenance tasks")
    registry.seal()
    return registry


def configured_checks(cfg):
    from ..status import GROUPS
    from .plugins import enabled_trusted_plugins

    registry = ContributionRegistry()
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.health_checks:
            if (type(spec) is not HealthCheck or not _owned(spec.key, plugin)
                    or not isinstance(spec.label, str) or not spec.label.strip()
                    or len(spec.label) > 160 or not spec.label.isprintable()
                    or spec.group not in GROUPS or not callable(spec.check)):
                raise ValueError("invalid module health check")
            registry.register(spec.key, spec)
    if len(registry.keys()) > _MAX_CONTRIBUTIONS:
        raise ValueError("too many module health checks")
    registry.seal()
    return registry


def health_rows(cfg):
    """Existing health rows, with no callback exception text or native payload."""
    from ..status import Row, OK, FAIL

    if demo.is_on():
        return []
    rows = []
    for spec in configured_checks(cfg).values():
        try:
            healthy = spec.check() is True
        except Exception:
            log.warning("module health check failed: %s", spec.key)
            healthy = False
        rows.append(Row(OK if healthy else FAIL, spec.label, group=spec.group,
                        key="extension." + spec.key))
    return rows


class MaintenanceLoop:
    """Monotonic cadence with live module gates and no overlapping invocations."""

    def __init__(self, *, clock=time.monotonic, config_loader=config.load):
        self._clock = clock
        self._config_loader = config_loader
        self._last = {}  # only currently enabled tasks
        self._lock = threading.Lock()

    def tick(self):
        if demo.is_on() or not self._lock.acquire(blocking=False):
            return 0
        count = 0
        try:
            tasks = configured_tasks(self._config_loader())
            self._last = {key: when for key, when in self._last.items() if key in tasks.keys()}
            for task in tasks.values():
                if demo.is_on():
                    break
                now = self._clock()
                last = self._last.get(task.key)
                if last is not None and now - last < task.interval_seconds:
                    continue
                # Failed attempts are also charged, preventing a tight retry loop.
                self._last[task.key] = now
                try:
                    task.run()
                    count += 1
                except Exception:
                    log.warning("module maintenance failed: %s", task.key)
            return count
        finally:
            self._lock.release()
