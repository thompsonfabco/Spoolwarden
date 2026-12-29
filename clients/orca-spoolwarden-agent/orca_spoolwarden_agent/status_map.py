"""Mapping from Hub `gateway-status.json` snapshots to Orca Slicer's native `print` envelope."""
from __future__ import annotations

import math

STATE_MAP = {
    "idle": "IDLE",
    "ready": "IDLE",
    "printing": "RUNNING",
    "running": "RUNNING",
    "preparing": "PREPARE",
    "prepare": "PREPARE",
    "slicing": "SLICING",
    "paused": "PAUSE",
    "pause": "PAUSE",
    "finished": "FINISH",
    "finish": "FINISH",
    "complete": "FINISH",
    "completed": "FINISH",
    "failed": "FAILED",
    "error": "FAILED",
    "held": "PAUSE",
    "approval_required": "PAUSE",
    "awaiting_approval": "PAUSE",
    "quarantined": "PAUSE",
    "offline": "OFFLINE",
    "unavailable": "OFFLINE",
    "unknown": "OFFLINE",
}  # normalized mapping from Hub gateway state strings to Orca gcode_state values


def _known(value) -> float | None:
    """A reading as a number; None when it is not known. Orca leaves a null reading out of its update."""
    try:
        number = float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number is not None and math.isfinite(number) else None


def _known_int(value) -> int | None:
    """`_known` as a whole number."""
    number = _known(value)
    return int(number) if number is not None else None


def _pick(mapping: dict, *keys: str):
    """Return the first non-None value for keys in mapping, or None."""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def clear_stale_state(*, reason: str = "disconnected", temps: dict | None = None) -> dict:
    """Return a clean disconnected `print` envelope with zeroed progress. Each temperature is None, not known, unless
    `temps` (the frame's own `temperatures_c`) has it: a 0 would say that a heater is cold or off."""
    temps = temps or {}
    return {
        "print": {
            "gcode_state": "OFFLINE",
            "mc_percent": 0,
            "mc_remaining_time": 0,
            "nozzle_temper": _known(temps.get("nozzle")),
            "nozzle_target_temper": _known(temps.get("nozzle_target")),
            "bed_temper": _known(temps.get("bed")),
            "bed_target_temper": _known(temps.get("bed_target")),
            "chamber_temper": _known(temps.get("chamber")),
            "subtask_name": "",
            "spoolwarden_available": False,
            "spoolwarden_reason": reason,
        }
    }


def _percent(snapshot: dict) -> int | None:
    """The progress from 0 to 100; None when it is not known."""
    percent = _known_int(_pick(snapshot, "progress_percent", "mc_percent"))
    return max(0, min(100, percent)) if percent is not None else None


def _remaining_minutes(snapshot: dict) -> int | None:
    """Orca's mc_remaining_time is minutes: the Hub's remaining_seconds / eta_seconds rounded up (RTA-X0147); an
    mc_remaining_time already in the snapshot is Orca's own minutes. None when it is not known."""
    seconds = _known_int(_pick(snapshot, "remaining_seconds", "eta_seconds"))
    if seconds is not None:
        return max(0, -(-seconds // 60))
    minutes = _known_int(snapshot.get("mc_remaining_time"))
    return max(0, minutes) if minutes is not None else None


STARTING = ("PREPARE", "SLICING")  # Orca states before the first layer: a print that has no reading yet has just started
UNDER_WAY = (*STARTING, "RUNNING", "PAUSE")  # Orca states of a print that has not ended


def start_at_zero(envelope: dict, ended: bool) -> tuple[dict, bool]:
    """(envelope, ended) with progress 0 for a new print until its first reading: Orca keeps its last number for a null,
    the 100 of the print before. `ended`: the last job state heard was the end of a print or an idle printer, or the new
    print since then has no reading yet. Progress that is lost during a print stays null."""
    frame = envelope["print"]
    if frame["gcode_state"] not in UNDER_WAY:
        return envelope, ended or frame["gcode_state"] != "OFFLINE"     # offline says nothing about the print
    if frame["mc_percent"] is not None:
        return envelope, False
    if not ended and frame["gcode_state"] not in STARTING:
        return envelope, False
    return {"print": {**frame, "mc_percent": 0}}, True


def map_gateway_status(snapshot: dict) -> dict:
    """Translate a Hub `gateway-status.json` snapshot into Orca's native `print` JSON envelope."""
    if not isinstance(snapshot, dict):
        return clear_stale_state(reason="invalid_snapshot")
    temps = snapshot.get("temperatures_c") if isinstance(snapshot.get("temperatures_c"), dict) else {}
    conn_state = str(snapshot.get("connection_state") or "").strip().lower()
    # Only the job state of a stale frame is old: the Hub still gives the temperatures it knows to be current.
    current = temps if snapshot.get("available") is not False and conn_state not in ("offline", "disconnected") else None
    if snapshot.get("stale") is True or snapshot.get("available") is False:
        return clear_stale_state(reason=str(snapshot.get("reason") or "stale"), temps=current)

    if conn_state in ("offline", "stale", "disconnected"):
        return clear_stale_state(reason=str(snapshot.get("reason") or conn_state), temps=current)

    raw_state = str(
        snapshot.get("gcode_state")
        or snapshot.get("printer_state")
        or snapshot.get("state")
        or ("idle" if conn_state == "connected" else "offline")
    ).strip().lower()
    gcode_state = STATE_MAP.get(raw_state, "OFFLINE")
    held = raw_state in ("held", "approval_required", "awaiting_approval", "quarantined") or bool(
        snapshot.get("approval_held")
    )

    nozzle_val = _pick(snapshot, "nozzle_temp", "nozzle_temper")
    if nozzle_val is None:
        nozzle_val = temps.get("nozzle")
    nozzle_target_val = _pick(snapshot, "nozzle_target_temp", "nozzle_target_temper")
    if nozzle_target_val is None:
        nozzle_target_val = temps.get("nozzle_target")
    bed_val = _pick(snapshot, "bed_temp", "bed_temper")
    if bed_val is None:
        bed_val = temps.get("bed")
    bed_target_val = _pick(snapshot, "bed_target_temp", "bed_target_temper")
    if bed_target_val is None:
        bed_target_val = temps.get("bed_target")
    chamber_val = _pick(snapshot, "chamber_temp", "chamber_temper")
    if chamber_val is None:
        chamber_val = temps.get("chamber")

    envelope: dict[str, object] = {
        "gcode_state": gcode_state,
        "mc_percent": _percent(snapshot),
        "mc_remaining_time": _remaining_minutes(snapshot),
        "nozzle_temper": _known(nozzle_val),
        "nozzle_target_temper": _known(nozzle_target_val),
        "bed_temper": _known(bed_val),
        "bed_target_temper": _known(bed_target_val),
        "chamber_temper": _known(chamber_val),
        "subtask_name": str(snapshot.get("job_name") or snapshot.get("subtask_name") or ""),
        "spoolwarden_available": gcode_state != "OFFLINE",
        "spoolwarden_held": held,
    }
    if snapshot.get("held_reason"):
        envelope["spoolwarden_held_reason"] = str(snapshot["held_reason"])
    if snapshot.get("endpoint_id"):
        envelope["spoolwarden_endpoint_id"] = str(snapshot["endpoint_id"])
    return {"print": envelope}
