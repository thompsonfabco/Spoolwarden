"""Trusted feature maintenance and public-safe health checks.

Register tasks and checks on an enabled built-in HubPlugin. The Hub watcher
runs maintenance serially, at most once per cadence; the owning feature must
provide bounded callbacks, safe retries, and its own authorization where
needed. Neither this registry nor a task's name confers privileged access.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
import logging
import math
import re
import threading
import time

from .. import config, database_ask, datastore_mode, demo, moved_store, operational_state
from .registry import ContributionRegistry

log = logging.getLogger(__name__)
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,95}")
_MIN_INTERVAL = 300
_MAX_INTERVAL = 7 * 86400
_MAX_CONTRIBUTIONS = 128
FILE = "maintenance-schedule.json"
_ATTEMPTS = None  # lazily initialized Records for ops.maintenance_attempt (breaks plugin import cycle)


def _attempts():
    global _ATTEMPTS
    if _ATTEMPTS is None:
        from ..enterprise.store.repos import forms
        _ATTEMPTS = forms.Records("ops.maintenance_attempt", ("task_key",))
    return _ATTEMPTS


@dataclass(frozen=True)
class MaintenanceTask:
    key: str  # module-owned stable identifier
    interval_seconds: int
    run: Callable[[], None]  # bounded, idempotent maintenance; not a rule executor
    revision: int = 1  # bump when the task's cadence or meaning changes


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
                    or type(spec.revision) is not int or not 1 <= spec.revision <= 1000000
                    or not callable(spec.run)):
                raise ValueError("invalid module maintenance task")
            registry.register(spec.key, spec)
    # Core-owned summaries have no plugin descriptor. A saved opt-in activates their bounded due check.
    from .. import modules, operations_assurance, workshop_digest
    if "server" in modules.enabled(cfg):
        registry.register("server.operations-history", MaintenanceTask("server.operations-history",
                          operations_assurance.INTERVAL, operations_assurance.sample))
    # In the database the task is always registered and finds nothing to do: validating modules asks no database.
    if "server" in modules.enabled(cfg) and (moved_store.in_database("O23") or workshop_digest.path().exists()):
        registry.register("server.workshop-digest", MaintenanceTask("server.workshop-digest", 300, workshop_digest.tick))
    if "printers" in modules.enabled(cfg) and (moved_store.in_database("O25")
                                               or (config.paths().state / "printer-care").is_dir()):
        from .. import printer_care
        registry.register("printers.service-due", MaintenanceTask("printers.service-due", 3600, printer_care.due_check))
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


def _growth_checks(cfg):
    """Read forecasts only while rendering Checks, never during module validation."""
    from .. import modules, operations_assurance
    if "server" in modules.enabled(cfg) and operations_assurance.enabled():
        forecast = operations_assurance.report()
        if datastore_mode.postgres_bound() or "enterprise" in modules.enabled(cfg):
            forecast["postgres_forecast"] = operations_assurance.enterprise_capacity().get("forecast")
        for kind in ("inventory", "telemetry", "postgres"):
            bounds = forecast.get(kind + "_forecast")
            if bounds:
                key = "server." + kind + "-growth"
                yield HealthCheck(key, kind.title() + " storage growth forecast (seven-day horizon)",
                                  "Hub", lambda b=bounds: b["earliest_days"] > 7)


def health_rows(cfg):
    """Existing health rows, with no callback exception text or native payload."""
    from ..status import Row, UnreadRow, OK, FAIL

    if demo.is_on():
        return []
    rows = []
    checks = list(configured_checks(cfg).values())
    try:
        with moved_store.shared():
            checks.extend(_growth_checks(cfg))
    except moved_store.Unreachable:
        why, fix = database_ask.say_unread()
        rows.append(UnreadRow(FAIL, f"Storage growth could not be read ({why}).", fix,
                              group="Hub", key="extension.maintenance"))
    except datastore_mode.DatastoreRefused as exc:
        rows.append(Row(FAIL, datastore_mode.refusal_fields(exc)["message"], exc.action,
                        group="Hub", key="extension.maintenance"))
    for spec in checks:
        before = database_ask.misses()      # a check that could not read says nothing about the alert
        try:
            healthy = spec.check() is True
        except Exception as exc:
            refused = datastore_mode.refusal_from(exc)
            if refused is not None:
                rows.append(Row(FAIL, f'{spec.label}: {datastore_mode.refusal_fields(refused)["message"]}',
                                refused.action, group=spec.group, key="extension." + spec.key))
                continue
            log.warning("module health check failed: %s", spec.key)
            healthy = False
        kind = UnreadRow if database_ask.misses() != before else Row
        rows.append(kind(OK if healthy else FAIL, spec.label, group=spec.group, key="extension." + spec.key))
    return rows


class MaintenanceLoop:
    """Durable per-task cadence with live gates and no overlapping invocations.

    Persist the attempt before dispatch, not after. An interrupted attempt
    waits a full cadence rather than immediately rerunning on restart.
    Tasks must be idempotent; this is not a transactional side-effect journal.
    """

    def __init__(self, *, clock=time.monotonic, wall_clock=time.time,
                 config_loader=config.load, path=None):
        self._clock = clock
        self._wall = wall_clock
        self._config_loader = config_loader
        self._path = path  # optional explicitly supplied local test path
        self._last = {}  # monotonic attempt times in this process
        self._lock = threading.Lock()
        self._paused = {}  # last refusal per schedule or task, to warn once per transition

    def _pause(self, key, exc):
        state = (exc.reason, exc.action)
        if self._paused.get(key) != state:
            log.warning("module maintenance refused: %s: %s %s", key, exc, exc.action)
            self._paused[key] = state

    def _resume(self, key):
        if self._paused.pop(key, None) is not None:
            log.info("module maintenance resumed: %s", key)

    def _file(self):
        return self._path if self._path is not None else config.paths().state / FILE

    def _load(self):
        if moved_store.in_database("O24"):
            with moved_store.read() as tx:
                value = {"version": 1, "tasks": {
                    row["task_key"]: {"revision": row["revision"], "attempted_at": row["attempted_at"].timestamp()}
                    for row in _attempts().rows(tx)}}
        else:
            path = self._file()
            datastore_mode.guard_store("O24", path)
            value = operational_state.read(path, {"version": 1, "tasks": {}})
        if (not isinstance(value, dict) or value.get("version") != 1
                or not isinstance(value.get("tasks"), dict) or len(value["tasks"]) > _MAX_CONTRIBUTIONS):
            raise ValueError("invalid maintenance schedule")
        for key, row in value["tasks"].items():
            if (not isinstance(key, str) or not _KEY.fullmatch(key)
                    or not isinstance(row, dict) or type(row.get("revision")) is not int
                    or not 1 <= row["revision"] <= 1000000
                    or type(row.get("attempted_at")) not in (float, int)
                    or not 0 <= row["attempted_at"] <= 10**12
                    or not math.isfinite(row["attempted_at"])):
                raise ValueError("invalid maintenance schedule entry")
        return value

    def _save(self, value):
        if moved_store.in_database("O24"):
            with moved_store.write() as tx:
                attempts = _attempts()
                for row in attempts.rows(tx):
                    if row["task_key"] not in value["tasks"]:
                        attempts.delete(tx, {"task_key": row["task_key"]})
                for key, row in value["tasks"].items():
                    attempts.put(tx, {"task_key": key, "revision": row["revision"], "attempted_at":
                                      dt.datetime.fromtimestamp(row["attempted_at"], dt.timezone.utc)})
            return
        path = self._file()
        datastore_mode.guard_store("O24", path)
        operational_state.write(path, value)

    def tick(self):
        if demo.is_on() or not self._lock.acquire(blocking=False):
            return 0
        count = 0
        try:
            tasks = configured_tasks(self._config_loader())
            active = set(tasks.keys())
            history = "server.operations-history"
            if history in active:
                from .. import operations_assurance
                try:
                    if not operations_assurance.enabled():
                        active.remove(history)
                    self._resume(history)
                except datastore_mode.DatastoreRefused as exc:
                    # Preserve its last attempt until we can determine whether it is still enabled.
                    self._pause(history, exc)
            value = self._load()
            saved = value["tasks"]
            removed = set(saved) - active
            for key in removed:
                del saved[key]
            self._last = {key: item for key, item in self._last.items() if key in active}
            if removed:
                self._save(value)
            for task in tasks.values():
                if task.key not in active or (task.key == history and history in self._paused):
                    continue
                if demo.is_on():
                    break
                now, wall = self._clock(), self._wall()
                if not math.isfinite(wall) or not 0 <= wall <= 10**12:
                    raise ValueError("invalid maintenance clock")
                prior = saved.get(task.key)
                last = self._last.get(task.key)
                if last is not None and last[0] == task.revision:
                    if now - last[1] < task.interval_seconds:
                        continue
                elif prior is not None and prior["revision"] == task.revision:
                    elapsed = wall - prior["attempted_at"]
                    if elapsed < 0:
                        # Clock moved backward. Re-anchor conservatively and
                        # wait a full interval, rather than stall indefinitely.
                        prior["attempted_at"] = wall
                        self._save(value)
                        self._last[task.key] = (task.revision, now)
                        continue
                    if elapsed < task.interval_seconds:
                        self._last[task.key] = (task.revision, now - elapsed)
                        continue
                # Fail closed on a storage error: no unrecorded task dispatch.
                saved[task.key] = {"revision": task.revision, "attempted_at": wall}
                self._save(value)
                self._last[task.key] = (task.revision, now)
                if demo.is_on():
                    break
                try:
                    from ..plugins.print_management import control_gate

                    with control_gate.forbid_printer_actuation():
                        task.run()
                    count += 1
                except Exception as exc:
                    refused = datastore_mode.refusal_from(exc)
                    if refused is not None:
                        log.warning("module maintenance refused: %s: %s %s", task.key, refused, refused.action)
                    else:
                        log.warning("module maintenance failed: %s", task.key)
            self._resume(FILE)
            return count
        except datastore_mode.DatastoreRefused as exc:
            self._pause(FILE, exc)
            return count
        finally:
            self._lock.release()
