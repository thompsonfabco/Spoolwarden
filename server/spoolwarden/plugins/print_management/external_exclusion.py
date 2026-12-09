"""External control-ownership qualification (PM-506) and fault-injection harness (PM-503)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable
from uuid import UUID

from . import dispatch_ports as ports

EXCLUSION_MODES = frozenset({"conditional_device_guard", "external_exclusion", "unqualified"})  # Valid PM-506 modes.
QUALIFIED_MODES = frozenset({"conditional_device_guard", "external_exclusion"})  # Modes permitting auto_start.
FAULT_MODES = frozenset({
    "pre_admit_disarm",
    "post_admit_disarm_race",
    "pre_socket_crash",
    "post_start_lost_ack",
    "worker_reboot",
    "principal_revocation",
    "duplicate_wakeup",
    "external_start_race",
})  # Deterministic software fault-injection scenarios for PM-503/PM-506.


class ExternalExclusionUnqualified(ports.DispatchHeld):
    """Raised when auto_start is attempted without a valid PM-506 qualification."""

    code = "external_exclusion_unqualified"  # Stable reason code for unqualified external exclusion.

    def __init__(self, message: str = "external_exclusion_unqualified") -> None:
        super().__init__(message)


@dataclass(frozen=True)
class ExternalExclusion:
    """Recorded PM-506 external control exclusion or conditional device guard qualification."""

    printer_id: str  # Printer identifier covered by this qualification.
    qualification_id: UUID  # Associated profile_qualification UUID.
    mode: str  # Qualification mode: conditional_device_guard, external_exclusion, or unqualified.
    resident_queue_verified: bool  # True when Moonraker job queue is empty and auto-transition/load_on_startup are off.
    startup_macro_verified: bool  # True when no startup/auto-run macros can initiate prints autonomously.
    delayed_action_verified: bool  # True when no delayed_gcode blocks can initiate prints autonomously.
    alternate_paths_inventory: dict[str, Any]  # Inventory of touchscreen, cloud, VPN, HA, and native routes.
    residual_limits: str  # Signed site-specific residual risk statement.
    evidence_digest: str  # SHA-256 hex digest of the qualification evidence bundle.
    invalidated_at: datetime | None = None  # Non-null once superseded or invalidated by config drift.


@dataclass(frozen=True)
class FaultPlan:
    """Deterministic fault-injection plan for PM-503 and PM-506 software verification."""

    mode: str  # One of FAULT_MODES identifying the injected failure boundary.
    inject_before_admit: bool = False  # True to fire fault before admit_send commits.
    inject_pre_send: bool = False  # True to fire fault in _pre_send_check before socket write.
    inject_post_send: bool = False  # True to fire fault after socket write before outcome commit.
    external_state: str = "printing"  # Simulated printer state during an external_start_race.
    metadata: dict[str, Any] = field(default_factory=dict)  # Optional scenario-specific parameters.


def inspect_adapter_exclusion(client) -> dict[str, Any]:
    """Inspect Moonraker resident queue, startup macros, and delayed_gcode ownership."""
    snapshot = client.query({"configfile": ["settings", "warnings"]})
    config_block = snapshot.get("configfile", {})
    settings = config_block.get("settings") or {}
    warnings = config_block.get("warnings")
    backend = client.server_config()
    queue_config = backend.get("job_queue") if isinstance(backend, dict) else None
    queue = client._call("GET", "/server/job_queue/status")
    print_stats = client.query({"print_stats": ["state", "filename"]}).get("print_stats", {})

    reasons: list[str] = []
    resident_queue_ok = (
        isinstance(queue, dict)
        and warnings == []
        and isinstance(queue_config, dict)
        and queue_config.get("automatic_transition") is False
        and queue_config.get("load_on_startup") is False
        and queue.get("queued_jobs") == []
        and queue.get("queue_state") not in ("ready", "starting")
    )
    if not resident_queue_ok:
        reasons.append("resident_queue_active_or_unverified")

    delayed_blocks = [
        key for key in settings
        if key.lower() == "delayed_gcode" or key.lower().startswith("delayed_gcode ")
    ]
    delayed_action_ok = len(delayed_blocks) == 0
    if not delayed_action_ok:
        reasons.append("delayed_gcode_present")

    startup_macros = [
        key for key, val in settings.items()
        if key.lower().startswith("gcode_macro ")
        and isinstance(val, dict)
        and (val.get("initial_duration") or val.get("on_startup"))
    ]
    startup_macro_ok = len(startup_macros) == 0
    if not startup_macro_ok:
        reasons.append("startup_macro_present")

    return {
        "resident_queue_verified": resident_queue_ok,
        "startup_macro_verified": startup_macro_ok,
        "delayed_action_verified": delayed_action_ok,
        "print_stats_state": print_stats.get("state"),
        "reasons": reasons,
    }


def verify_conditional_start_guard(
    client,
    *,
    expected_idle_state: str = "idle",
    expected_idle_states: tuple[str, ...] | frozenset[str] | None = None,
) -> bool:
    """Re-verify printer idle state and empty resident queue immediately prior to start."""
    report = inspect_adapter_exclusion(client)
    if not report["resident_queue_verified"] or not report["delayed_action_verified"]:
        raise ExternalExclusionUnqualified("external_exclusion_unqualified")
    allowed_states = (
        frozenset(expected_idle_states)
        if expected_idle_states is not None
        else (
            frozenset({"idle", "standby", "complete", "cancelled"})
            if expected_idle_state == "idle"
            else frozenset({expected_idle_state})
        )
    )
    if report["print_stats_state"] not in allowed_states:
        raise ports.PreSendAborted("conditional_device_guard_busy")
    return True


def assert_qualified_for_auto_start(exclusion: ExternalExclusion | dict[str, Any] | None) -> None:
    """Refuse auto_start unless a non-invalidated qualified PM-506 record is present."""
    if exclusion is None:
        raise ExternalExclusionUnqualified("external_exclusion_unqualified")
    if isinstance(exclusion, ExternalExclusion):
        mode = exclusion.mode
        invalidated_at = exclusion.invalidated_at
        rq = exclusion.resident_queue_verified
        sm = exclusion.startup_macro_verified
        da = exclusion.delayed_action_verified
    else:
        mode = exclusion.get("mode")
        invalidated_at = exclusion.get("invalidated_at")
        rq = bool(exclusion.get("resident_queue_verified"))
        sm = bool(exclusion.get("startup_macro_verified"))
        da = bool(exclusion.get("delayed_action_verified"))

    if invalidated_at is not None or mode not in QUALIFIED_MODES:
        raise ExternalExclusionUnqualified("external_exclusion_unqualified")
    if mode == "external_exclusion" and not (rq and sm and da):
        raise ExternalExclusionUnqualified("external_exclusion_unqualified")


def build_fault_pre_send_hook(plan: FaultPlan, *, on_trigger: Callable[[], None] | None = None) -> Callable[[], None]:
    """Create a deterministic pre_send_hook for PM-503/PM-506 fault-injection tests."""
    if plan.mode not in FAULT_MODES:
        raise ValueError(f"unsupported fault mode: {plan.mode}")

    def _hook() -> None:
        if on_trigger is not None:
            on_trigger()
        if not plan.inject_pre_send:
            return
        if plan.mode in ("pre_admit_disarm", "post_admit_disarm_race"):
            raise ports.PreSendAborted("automation disarmed before send")
        if plan.mode in ("pre_socket_crash", "worker_reboot"):
            raise ports.PreSendAborted(f"injected fault: {plan.mode}")
        if plan.mode == "external_start_race":
            raise ports.PreSendAborted("conditional_device_guard_busy")

    return _hook
