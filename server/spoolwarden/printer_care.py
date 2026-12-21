"""Canonical printer maintenance facts and immutable completions, shared by printer care and PM readers.

A completion records the baseline of the named schedule for this configured printer. Its ID is a
reference for production workflows; it confers no interlock, dispatch decision or hold clearance.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
import uuid
from sys import float_info

from . import config, datastore_mode, demo, moved_store, operational_state, printer_observations
from . import printer_care_baseline as baseline

_LOCK = threading.Lock()  # Serialize edits and idempotency receipts for the Hub-owned records.
UNITS = ("days", "hours", "grams")  # Schedule dimensions supported by the shared maintenance contract.
DOWNTIME = ("service", "mechanical", "material", "operator", "network", "unknown")  # Manual reason labels.
FAILURES = ("adhesion", "feed", "mechanical", "material", "thermal", "operator", "cancelled", "unknown")  # Operator taxonomy.


def _guarded_path(pid):
    path = _path(pid)
    datastore_mode.guard_store("O25", path.parent)
    datastore_mode.guard_store("O25", path)
    return path


def _path(pid):
    name = hashlib.sha256(pid.encode()).hexdigest() + ".json"
    return demo.where(config.paths().state / "printer-care" / name, "printer-care/" + name)


def recorded(pid):
    """Whether anything is recorded for this printer."""
    if moved_store.in_database("O25"):
        from .enterprise.store.repos import operations_c
        with moved_store.read() as tx:
            return operations_c.has_care(tx, pid)
    return _guarded_path(pid).exists()


def _read(pid):
    empty = {"version": 1, "printer": pid, "schedules": {}, "completions": [], "downtime": [], "failures": {},
             "capability": {}, "receipts": {}, "meters": {}}
    if moved_store.in_database("O25"):
        from .enterprise.store.repos import operations_c
        with moved_store.read() as tx:
            state = operations_c.load_care(tx, pid) or empty
    else:
        state = operational_state.read(_guarded_path(pid), empty)
    if state.get("version") != 1 or state.get("printer") != pid:
        raise ValueError("Invalid printer maintenance record.")
    return state


def _write(pid, state):
    """Save under `_LOCK`; only the Hub process writes these records."""
    if not moved_store.in_database("O25"):
        operational_state.write(_guarded_path(pid), state)
        return
    raw = json.dumps(state, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > operational_state.MAX_BYTES:     # the file's ceiling
        raise ValueError("operational state exceeds size limit")
    from .enterprise.store.repos import operations_c
    with moved_store.write() as tx:
        operations_c.save_care(tx, pid, state)


def _text(value, length, required=True):
    if not isinstance(value, str) or len(value) > length or (required and not value.strip()):
        raise ValueError("Provide text within the allowed length.")
    return value.strip()


def _number(value, maximum, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= maximum or not math.isfinite(value) or positive and not value:
        raise ValueError("Number is outside the allowed range.")
    return value


def _known_meter(state, unit, now):
    if unit == "days":
        return now / 86400
    meter = state["meters"].get(unit)
    return meter["total"] if meter else None


def _evidence(state, unit):
    """Only validated lifetime totals can supply a service baseline."""
    pid = state["printer"]
    records = state.get("meter_history", {})
    if not isinstance(records, dict):
        raise ValueError("Invalid meter history.")
    history = baseline.restore_history(pid, unit, records[unit]) if unit in records else ()
    meter = state["meters"].get(unit)
    if meter is None:
        return history, None
    if not isinstance(meter, dict) or not {"at", "total", "source", "reading"} <= meter.keys():
        raise ValueError("Invalid current meter.")
    current = baseline.LifetimeReading(pid, unit, meter["at"], meter["total"], meter["source"])
    # Validate separately so a full history can still be used for a completion.
    baseline.history_record(pid, unit, (current,))
    if history:
        last = history[-1]
        if (current.at < last.at or current.total < last.total
                or (current.at == last.at and current != last)):
            raise ValueError("Meter history conflicts with the current reading.")
    return history, current


def _service_baseline(state, task, common, serviced, fingerprint):
    unit = task["unit"]
    if unit == "days":
        return _known_meter(state, unit, serviced), None
    history, current = _evidence(state, unit)
    now = common["at"]
    service = baseline.Service(state["printer"], uuid.UUID(task["id"]), uuid.UUID(common["id"]),
                               common["actor"], fingerprint, unit, serviced)
    resolved = baseline.resolve_baseline(service, history, scheduled_at=task["at"], recorded_at=now, current=current)
    return resolved.baseline, resolved.meter_source


def _initialize_schedules(state, unit, total):
    completed = {row.get("schedule") for row in state["completions"]}
    for task in state["schedules"].values():
        if (task["unit"] == unit and task["baseline"] is None and "completion" not in task
                and "serviced_at" not in task and task["id"] not in completed):
            task["baseline"] = total


def update_meter(state, unit, sample, source, at, *, incremental=False):
    """Stage one accepted lifetime observation together with its instrument state."""
    history, current = _evidence(state, unit)
    if current and current.at >= at:
        return False
    # A changed instrument/source needs its own baseline. Never count its initial value twice.
    total = sample
    if current:
        # Stored observations can exceed the manual entry limit.
        previous = _number(state["meters"][unit]["reading"], float_info.max)
        total = current.total
        if incremental:
            # Usage rows are deltas. A reset can leave the raw meter below lifetime.
            total += sample
            sample = _number(previous + sample, float_info.max)
        elif current.source == source:
            total += sample if sample < previous else sample - previous
    reading = baseline.LifetimeReading(state["printer"], unit, at, total, source)
    updated = baseline.append_reading(history, reading)
    record = baseline.history_record(state["printer"], unit, updated)
    state.setdefault("meter_history", {})[unit] = record
    state["meters"][unit] = {"reading": sample, "source": source, "at": at, "total": total}
    _initialize_schedules(state, unit, total)
    return True


def _observe(state, unit, sample, source, now, *, incremental=False):
    try:
        return update_meter(state, unit, sample, source, now, incremental=incremental)
    except ValueError as exc:
        # A refused history must not consume usage IDs or starve the other meter.
        logging.getLogger(__name__).warning("Printer care %s observation refused: %s", unit, exc)
        return False


def refresh(pid, now):
    """Increment observed lifetime counters from retained transaction IDs and disjoint witnessed print intervals."""
    from . import analytics, enterprise, operating_report
    if enterprise.is_enabled() or demo.is_on() or not recorded(pid):
        return
    with _LOCK:
        state = _read(pid)
        if not state["schedules"]:
            return
        changed = False
        source = printer_observations.totals(pid)
        hours = state["meters"].get("hours", {})
        if "busy_seconds" in source and hours.get("source", "watcher") == "watcher":
            sample = source["busy_seconds"] / 3600
            if sample != hours.get("reading"):
                changed = _observe(state, "hours", sample, "watcher", now)
        if state["meters"].get("grams", {}).get("source", "usage") == "usage":
            expires = now - 90 * 86400
            previous = state.get("usage_ids", {})
            known = {k: v for k, v in previous.items() if v >= expires}
            added = False
            increment = 0
            for printer, _, row in analytics._collect_entries(90, pid, source_ids=True):
                stamp = operating_report._time(row)
                grams = operating_report._stored_grams(row.get("grams"))
                if printer != pid or not row.get("id") or row.get("undone") or not operating_report._public(row):
                    continue
                if stamp is None or not expires <= stamp <= now or grams is None or row["id"] in known:
                    continue
                known[row["id"]] = stamp
                increment += grams
                added = True
            # A new zero-gram transaction is evidence. Expiration alone never samples the meter.
            if added:
                if _observe(state, "grams", increment, "usage", now, incremental=True):
                    state["usage_ids"] = known
                    changed = True
            elif len(known) != len(previous):
                state["usage_ids"] = known
                changed = True
        if changed:
            # Recheck the observation source in case it was sealed during accounting.
            printer_observations.check(pid)
            _write(pid, state)


def due_check():
    from .bridge import registry
    first_refusal = None
    for pid, printer in registry.load().items():
        if not printer.configured:
            continue
        try:
            if recorded(pid):
                refresh(pid, time.time())
        except Exception as exc:
            refusal = datastore_mode.refusal_from(exc)
            if refusal is None:
                raise
            if first_refusal is None:
                first_refusal = refusal
            reason = refusal.reason if refusal.reason in datastore_mode.REASONS else "unknown"
            logging.getLogger(__name__).warning("printers.service-due refused printer=%s reason=%s",
                                                hashlib.sha256(pid.encode()).hexdigest()[:12], reason)
    if first_refusal is not None:
        raise first_refusal


def _schedule_view(state, task, now):
    current = _known_meter(state, task["unit"], now)
    due = None if current is None or task["baseline"] is None else max(0, task["baseline"] + task["every"] - current)
    return {**task, "remaining": due, "due": due == 0 if due is not None else None}


def view(pid, now=None):
    now = time.time() if now is None else now
    state = _read(pid)
    return {"printer": pid, "schedules": [_schedule_view(state, s, now) for s in state["schedules"].values()],
            "completions": state["completions"], "downtime": state["downtime"], "failures": state["failures"],
            "meters": state["meters"], "capability": state["capability"], "capability_history": state.get("capability_history", [])}


def compatible(capability, requirements):
    results = {}
    desired = requirements.get("temperature")
    if desired is not None:
        desired = _number(desired, 600, True)
    for key in ("abrasive", "flexible"):
        if requirements.get(key) is not None and type(requirements[key]) is not bool:
            raise ValueError("Invalid material requirement.")
    for key, needed in (("hardened", requirements.get("abrasive")), ("flexible", requirements.get("flexible"))):
        value = capability.get(key)
        if needed is False or value is True:
            results[key] = "supported"
        else:
            results[key] = "unsupported" if needed is True and value is False else "unknown"
    available = capability.get("temperature")
    results["temperature"] = ("unknown" if desired is None or available is None else
                              "unsupported" if available < desired else "supported")
    verdict = "unsupported" if "unsupported" in results.values() else "unknown" if "unknown" in results.values() else "supported"
    return {"result": verdict, "rules": results, "source": capability.get("source"), "advisory": True}


def material_matrix(pid, filaments, offset):
    """Use declared spool catalogue values. An undeclared requirement stays unknown."""
    from .operating_report import _public
    capability = _read(pid)["capability"]
    catalog = sorted((f for f in filaments if _public(f) and type(f.get("id")) is int), key=lambda f:f["id"])
    report = []
    for f in catalog[offset:offset + 100]:
        extra = f.get("extra") or {}
        def declared(key):
            value = extra.get(key)
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except ValueError:
                    return None
            return value
        temp = f.get("settings_extruder_temp") or declared("nozzle_temp_max")
        if type(temp) not in (int,float) or not math.isfinite(temp) or not 0 < temp <= 600:
            temp = None
        needs = {"temperature":temp}
        for key, source in (("abrasive","requires_hardened_nozzle"),("flexible","requires_flexible_feed")):
            value = declared(source)
            needs[key] = value if type(value) is bool else None
        report.append({"id":f["id"], "name":f.get("name") or "", "material":f.get("material"),
                       "requirements":needs, **compatible(capability, needs)})
    return {"rows":report, "next":offset + len(report) if len(catalog) > offset + len(report) else None}


def apply(pid, model, actor, data, evidence=None, now=None):
    demo.stop()
    now = time.time() if now is None else now
    ref = str(uuid.UUID(data["id"])) if isinstance(data.get("id"), str) else None
    if not ref:
        raise ValueError("A request identifier is required.")
    action = data.get("action")
    fingerprint = hashlib.sha256(json.dumps({k: v for k, v in data.items() if k != "code"}, sort_keys=True).encode()).hexdigest()
    with _LOCK:
        state = _read(pid)
        if ref in state["receipts"]:
            if state["receipts"][ref] != [action, actor, fingerprint]:
                raise ValueError("This request identifier is already in use.")
            return view(pid, now)
        common = {"id": ref, "at": now, "actor": actor, "printer": pid, "model": model, "source": "manual"}
        if action == "schedule":
            unit = data.get("unit")
            if unit not in UNITS:
                raise ValueError("Choose a supported schedule unit.")
            task = {**common, "task": _text(data.get("task"), 120), "unit": unit, "every": _number(data.get("every"), 10**9, True),
                    "guidance": _text(data.get("guidance"), 300), "baseline": _known_meter(state, unit, now)}
            state["schedules"][ref] = task
        elif action == "complete":
            task = state["schedules"].get(data.get("schedule"))
            if not task:
                raise ValueError("Unknown maintenance schedule.")
            serviced = _number(data.get("serviced_at", now), now)
            if serviced < task["at"] or serviced < task.get("serviced_at", 0):
                raise ValueError("The service date precedes the active schedule baseline.")
            value, source = _service_baseline(state, task, common, serviced, fingerprint)
            state["completions"].append({**common, "schedule": task["id"], "task": task["task"], "baseline": value, "serviced_at": serviced,
                                         "unit": task["unit"], "meter_source": source,
                                         "parts": _text(data.get("parts", ""), 180, False), "notes": _text(data.get("notes", ""), 400, False),
                                         "minutes": _number(data.get("minutes", 0), 10080)})
            task.update(baseline=value, completion=ref, serviced_at=serviced)
        elif action == "meter":
            unit = data.get("unit")
            if unit not in ("hours", "grams"):
                raise ValueError("Choose hours or grams.")
            sample = _number(data.get("reading"), 10**12)
            source = _text(data.get("source"), 100)
            if not update_meter(state, unit, sample, source, now):
                # A new request may acknowledge the exact current sample. After a reset
                # the raw instrument reading can differ from the lifetime total.
                current = state["meters"][unit]
                if (current["at"] != now or current["source"] != source
                        or _number(current["reading"], 10**12) != sample):
                    raise ValueError("The meter has a newer or conflicting reading.")
        elif action == "downtime":
            start, end = _number(data.get("start"), now), _number(data.get("end"), now)
            if end <= start or data.get("reason") not in DOWNTIME:
                raise ValueError("Choose a past interval and downtime reason.")
            if any(start < row["end"] and row["start"] < end for row in state["downtime"]):
                raise ValueError("The manual downtime interval overlaps another entry.")
            state["downtime"].append({**common, "start": start, "end": end, "reason": data["reason"]})
        elif action == "failure":
            if not evidence or data.get("reason") not in FAILURES:
                raise ValueError("Choose a visible failed or cancelled print.")
            event_id = str(evidence["id"])
            observed = (evidence.get("data") or {}).get("reason", "unknown")
            cancelled = observed in ("cancelled", "canceled", "cancel")
            if cancelled and data["reason"] != "cancelled":
                raise ValueError("This event records a cancellation.")
            state["failures"][event_id] = {**common, "event": evidence["id"], "reason": data["reason"],
                                           "observed": observed, "notes": _text(data.get("notes", ""), 400, False)}
        elif action == "capability":
            temp = data.get("temperature")
            facts = {key: data.get(key) for key in ("hardened", "flexible")}
            if any(v is not None and type(v) is not bool for v in facts.values()):
                raise ValueError("Choose installed capability values.")
            if state["capability"]:
                state.setdefault("capability_history", []).append(state["capability"])
            state["capability"] = {**common, **facts, "temperature": None if temp is None else _number(temp, 600, True),
                                   "source": _text(data.get("source"), 250)}
        else:
            raise ValueError("Unknown maintenance action.")
        state["receipts"][ref] = [action, actor, fingerprint]
        _write(pid, state)
        return view(pid, now)
