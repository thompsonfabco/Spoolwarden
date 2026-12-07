"""Idempotent production maintenance schedules, monotonic counters, and due-lock evaluation."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import logging

from ... import demo, modules
from ...core.maintenance import HealthCheck, MaintenanceTask
from ...enterprise import store
from ...enterprise.store.repos import production_analytics
from . import service

log = logging.getLogger(__name__)  # Module logger omitting printer identifiers and native errors.
TASK_KEY = "print_management.service_schedules"  # Stable MaintenanceTask key owned by print_management.
TASK_INTERVAL_SECONDS = 300  # Minimum 5-minute cadence per core.maintenance._MIN_INTERVAL.
HEALTH_CHECK_KEY = "print_management.maintenance_due"  # Public-safe HealthCheck key.
HEALTH_CHECK_LABEL = "Print management maintenance scheduler"  # Static redacted Overview label.
HEALTH_CHECK_GROUP = "Hub"  # Existing Overview status group.
ALLOWED_COUNTER_KINDS = frozenset({"hours", "cycles", "grams"})  # Monotonic maintenance counter kinds.
ALLOWED_TRIGGER_KINDS = frozenset({"hours", "cycles", "grams", "calendar_days"})  # Schedule trigger kinds.


def compute_monotonic_delta(last_raw: Decimal | float | int | None, current_raw: Decimal | float | int) -> Decimal:
    """Compute non-negative monotonic counter delta across device/watcher resets."""
    curr = Decimal(str(current_raw))
    if curr < Decimal("0"):
        raise ValueError("counter reading must be non-negative")
    if last_raw is None:
        return curr
    prev = Decimal(str(last_raw))
    if curr < prev:
        # Device or watcher counter reset; treat current reading as new positive delta.
        return curr
    return curr - prev


def advance_counter(
    printer_id: str,
    counter_kind: str,
    raw_reading: float | int | Decimal,
    source: str,
    *,
    observed_at: datetime | None = None,
    tx=None,
) -> dict:
    """Advance a printer's monotonic lifetime maintenance counter."""
    if demo.is_on():
        raise ValueError("maintenance counters unavailable during demo")
    if counter_kind not in ALLOWED_COUNTER_KINDS:
        raise ValueError("invalid counter_kind")
    if Decimal(str(raw_reading)) < Decimal("0"):
        raise ValueError("raw_reading must be non-negative")
    if tx is not None:
        return production_analytics.advance_maintenance_counter(
            tx,
            printer_id=printer_id,
            counter_kind=counter_kind,
            raw_reading=raw_reading,
            source=source,
            observed_at=observed_at,
        )
    with store.get("service").write.task("production_maintenance_tick") as write_tx:
        return production_analytics.advance_maintenance_counter(
            write_tx,
            printer_id=printer_id,
            counter_kind=counter_kind,
            raw_reading=raw_reading,
            source=source,
            observed_at=observed_at,
        )


def service_schedules_tick(*, now: datetime | None = None, tx=None) -> dict:
    """Bounded idempotent maintenance schedule evaluation tick.

    Applies printer_guard.maintenance_locked ONLY when manual_execution is active;
    in observe_only mode, emits informational due records without locking dispatch.
    """
    if demo.is_on():
        return {"outcome": "skipped", "due_created": 0, "locked": 0}

    try:
        status = service.status()
    except modules.ModuleError:
        return {"outcome": "disabled", "due_created": 0, "locked": 0}

    capabilities = set(status.get("capabilities") or ())
    if "maintenance_schedule" not in capabilities:
        return {"outcome": "disabled", "due_created": 0, "locked": 0}

    enforce_locks = "manual_execution" in capabilities
    if tx is not None:
        return production_analytics.evaluate_maintenance(tx, now=now, enforce_locks=enforce_locks)
    with store.get("service").write.task("production_maintenance_tick") as write_tx:
        return production_analytics.evaluate_maintenance(write_tx, now=now, enforce_locks=enforce_locks)


def maintenance_due_health() -> bool:
    """Side-effect-free public-safe health check returning static availability boolean."""
    if demo.is_on():
        return False
    try:
        status = service.status()
        return status.get("state") in {"ENABLED/DISARMED", "DRAINING"}
    except Exception:
        return False


MAINTENANCE_TASK = MaintenanceTask(
    TASK_KEY,
    TASK_INTERVAL_SECONDS,
    service_schedules_tick,
)  # Registered MaintenanceTask for service schedule evaluation.

MAINTENANCE_HEALTH_CHECK = HealthCheck(
    HEALTH_CHECK_KEY,
    HEALTH_CHECK_LABEL,
    HEALTH_CHECK_GROUP,
    maintenance_due_health,
)  # Registered static redacted HealthCheck for Overview.
