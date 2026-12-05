"""Normalize contributed printer status for read-only clients.

Providers translate native reports into this bounded common shape. Unknown
fields are dropped: native payloads, credentials, URLs and arbitrary command
metadata must never pass through to a client. Legacy families are unchanged.
"""
from __future__ import annotations

import math
from datetime import datetime

_STATES = frozenset(("connected", "offline", "connecting", "not_configured",
                     "cert_changed", "unauthorized", "unknown_model", "klippy_not_ready"))
_JOBS = frozenset(("RUNNING", "PAUSE", "FINISH", "FAILED", "PREPARE", "SLICING", "IDLE", "UNKNOWN"))


_COMMANDS = ("pause", "resume", "stop", "light_on", "light_off")


def commands(value):
    """Only explicit, recognized capabilities; malformed declarations fail closed."""
    if not isinstance(value, (list, tuple)) or len(value) > len(_COMMANDS):
        return ()
    if any(not isinstance(item, str) or item not in _COMMANDS for item in value):
        return ()
    if len(set(value)) != len(value):
        return ()
    return tuple(action for action in _COMMANDS if action in value)


def normalized_state(value):
    return value if isinstance(value, str) and value in _STATES else "not_configured"


def _number(value, lo, hi):
    return value if type(value) in (int, float) and lo <= value <= hi and math.isfinite(value) else None


def _integer(value, lo, hi):
    return value if type(value) is int and lo <= value <= hi else None


def _text(value, limit):
    return value if isinstance(value, str) and len(value) <= limit and value.isprintable() else None


def _eta(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.isoformat() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _temp(value):
    if not isinstance(value, dict):
        return None
    current = _number(value.get("current"), -50, 1000)
    target = _number(value.get("target"), 0, 1000)
    return {"current": current, "target": target} if current is not None or target is not None else None


def _slots(value):
    """Accept complete snapshots of uniquely labelled filament inputs."""
    if not isinstance(value, list) or len(value) > 64:
        return []
    slots = []
    labels = set()
    for item in value:
        if not isinstance(item, dict):
            return []
        label = _text(item.get("label"), 64)
        present = item.get("present")
        if not label or not label.strip() or label in labels:
            return []
        if present is not None and type(present) is not bool:
            return []
        labels.add(label)
        slots.append({"label": label, "present": present,
                      "material": _text(item.get("material"), 64) if present is True else None})
    return slots


def normalize(report, *, brief=False):
    if not isinstance(report, dict):
        return None
    state = report.get("gcode_state")
    common = {
        "gcode_state": state if isinstance(state, str) and state in _JOBS else "UNKNOWN",
        "job": _text(report.get("job"), 160),
        "percent": _number(report.get("percent"), 0, 100),
        "remaining_min": _integer(report.get("remaining_min"), 0, 525600),
        "eta": _eta(report.get("eta")),
        "layer": _integer(report.get("layer"), 0, 1000000),
        "total_layers": _integer(report.get("total_layers"), 0, 1000000),
    }
    if brief:
        return common
    temps = report.get("temps")
    if not isinstance(temps, dict):
        temps = {}
    nozzles = temps.get("nozzle")
    common.update({
        "temps": {"nozzle": [t for item in nozzles[:16] if (t := _temp(item)) is not None]
                  if isinstance(nozzles, list) else [],
                  "bed": _temp(temps.get("bed")), "chamber": _temp(temps.get("chamber"))},
        "ams": [], "hms": [], "notes": [], "auto_possible": False, "auto": None,
        "light": report.get("light") if report.get("light") in ("on", "off") else None,
    })
    if "slots" in report:
        common["slots"] = _slots(report["slots"])
    return common
