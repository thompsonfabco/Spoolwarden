"""User-specified material thresholds and age-based desiccant inspection reminders."""
from __future__ import annotations

import hashlib
import math
import threading
from datetime import date, timedelta

from ... import config, datastore_mode, demo, moved_store, operational_state
from ...enterprise.store.repos import operations_b
from ...iso_time import parse_utc, utc_now

_LOCK = threading.RLock()  # Protect revision checks and atomic snapshots in the Hub process.


def _guard(path):
    datastore_mode.guard_store("O13", path.parent)
    datastore_mode.guard_store("O13", path)


def path_for(scope, authority):
    """The file of this scope's policies; in the database, the scope itself."""
    if moved_store.in_database("O13"):
        return operations_b.Scope(scope, authority)
    key = hashlib.sha256((scope + ":" + authority).encode()).hexdigest()
    name = f"environment/policies/{key}.json"
    return demo.where(config.paths().state / name, name)


def _text(body, key, *, required=True):
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > 120 or (value and not value.isprintable()):
        raise ValueError("Invalid " + key)
    value = value.strip()
    if required and not value:
        raise ValueError("Missing " + key)
    return value


def _date(text, now):
    try:
        parsed = date.fromisoformat(text)
    except (ValueError, TypeError):
        raise ValueError("Invalid replacement date") from None
    if parsed > now.date():
        raise ValueError("Replacement date is in the future")
    return parsed.isoformat()


def _load(path):
    empty = {"revision": 0, "thresholds": [], "desiccant": []}
    if moved_store.in_database("O13"):
        with moved_store.read() as tx:
            stored = operations_b.policy(tx, path)
        return empty if stored is None else stored
    _guard(path)
    return operational_state.read(path, empty)


def threshold_at(revisions, material, variant, as_of):
    """Evaluate an observation with the revision already effective at its timestamp."""
    instant = parse_utc(as_of)
    if instant is None:
        return None
    for key in (variant, ""):
        for row in reversed(revisions):
            if (row["material"].casefold() == material.casefold() and row["variant"].casefold() == key.casefold()
                    and parse_utc(row["effective_at"]) <= instant):
                return row
    return None


def _view(data, today):
    locations = {}
    for row in data["desiccant"]:
        due = date.fromisoformat(row["replaced_on"]) + timedelta(days=row["interval_days"])
        locations[row["location"].casefold()] = {**row, "due_on": due.isoformat(), "inspect": today >= due}
    return {"revision": data["revision"], "thresholds": data["thresholds"], "desiccant": list(locations.values())}


def status(path, *, now=None):
    with _LOCK:
        return _view(_load(path), utc_now(now).date())


def change(path, body, *, now=None):
    from .manual import SessionConflict
    now = utc_now(now)
    with _LOCK:
        data = _load(path)
        if type(body.get("revision")) is not int or body["revision"] != data["revision"]:
            raise SessionConflict("Environment policy changed. Refresh before editing.")
        version = data["revision"] + 1
        common = {"revision": version, "effective_at": now.isoformat()}
        if body.get("action") == "threshold":
            material = _text(body, "material")
            variant = _text(body, "variant", required=False)
            source = _text(body, "source")
            warn, clear = body.get("warn_rh"), body.get("clear_rh")
            if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (warn, clear))
                    or not 0 <= clear < warn <= 100):
                raise ValueError("Thresholds require 0 ≤ clear < warning ≤ 100 %RH")
            projection = {}
            low_c, high_c = body.get("min_temp_c"), body.get("max_temp_c")
            if low_c is not None or high_c is not None:
                if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (low_c, high_c))
                        or not -50 <= low_c < high_c <= 150):
                    raise ValueError("Temperature bands require two ordered limits between -50 and 150 °C")
                if body.get("max_gap_s") is None:
                    raise ValueError("Temperature exposure requires an observation gap policy")
                projection.update(min_temp_c=low_c, max_temp_c=high_c)
            if body.get("max_gap_s") is not None:
                for field, low, high in (("max_gap_s", 1, 86400), ("sustained_s", 1, 604800),
                                         ("min_coverage_pct", 1, 100), ("reminder_cooldown_days", 1, 3650)):
                    value = body.get(field)
                    if type(value) is not int or not low <= value <= high:
                        raise ValueError("Invalid projection policy: " + field)
                    projection[field] = value
                rate = body.get("door_rise_per_min")
                if rate is not None and (type(rate) not in (float, int) or not math.isfinite(rate) or not 0 < rate <= 100):
                    raise ValueError("Invalid humidity rise rate")
                baseline = body.get("door_baseline_s")
                if rate is not None and (type(baseline) is not int or not 1 <= baseline <= 86400):
                    raise ValueError("A door inference baseline of 1–86400 seconds is required")
                projection["door_rise_per_min"] = rate
                projection["door_baseline_s"] = baseline
            data["thresholds"].append({**common, **projection, "material": material, "variant": variant, "source": source,
                                       "warn_rh": warn, "clear_rh": clear, "provenance": "user_entered"})
        elif body.get("action") == "ack_drying":
            spool_id = body.get("spool_id")
            if type(spool_id) is not int or spool_id < 1:
                raise ValueError("Invalid spool number")
            data.setdefault("drying_ack", {})[str(spool_id)] = now.isoformat()
        elif body.get("action") == "desiccant":
            location = _text(body, "location")
            replaced = _date(body.get("replaced_on"), now)
            days = body.get("interval_days")
            if type(days) is not int or not 1 <= days <= 3650:
                raise ValueError("Inspection interval must be 1–3650 days")
            data["desiccant"].append({**common, "location": location, "replaced_on": replaced, "interval_days": days})
        else:
            raise ValueError("Unknown policy operation")
        data["revision"] = version
        if moved_store.in_database("O13"):
            operations_b.bounded(data)
            with moved_store.write() as tx:
                if not operations_b.save_policy(tx, path, data, expect=version - 1):
                    raise SessionConflict("Environment policy changed. Refresh before editing.")
            return _view(data, now.date())
        _guard(path)
        operational_state.write(path, data)
        return _view(data, now.date())
