"""Paired detector status; expiration changes freshness without clearing the low latch."""
from __future__ import annotations

import contextlib
import hashlib
import time

from ... import config, datastore_mode, demo, events, event_sink, modules, moved_store, operational_state
from ...enterprise.store.repos import operations_b
from ...telemetry_history import snapshot_lock
from ...telemetry_ingress import IngressDenied
from . import observations

KIND = "extension.environment_monitoring.battery_low"  # Momentary existing-channel warning for one low episode.


def _path():
    return demo.where(config.paths().state / "environment/battery.json", "environment/battery.json")


def _rows(path):
    if moved_store.in_database("O11"):
        with moved_store.read() as tx:
            return operations_b.batteries(tx)
    datastore_mode.guard_store("O11", path)
    return operational_state.read(path, {})


def _save(path, rows, device):
    """Save `rows`, of which only `device`'s entry changed."""
    if moved_store.in_database("O11"):
        with moved_store.write() as tx:
            operations_b.put_battery(tx, device, rows[device])
        return
    datastore_mode.guard_store("O11", path)
    operational_state.write(path, rows)


def settings(body):
    policy = body.get("battery_policy", "")
    if policy == "":
        return None
    return {"policy": observations._text(policy, "detector threshold policy"),
            "fresh_s": _window(body.get("battery_fresh_s"))}


def _window(value):
    if type(value) is not int or not 60 <= value <= 86400:
        raise ValueError("Battery report freshness must be 60 to 86400 seconds")
    return value


def present(binding, *, now=None):
    now = time.time() if now is None else now
    state = _rows(_path()).get(binding["device"], {})
    policy = binding.get("battery")
    if not policy or state.get("epoch") != binding["epoch"] or state.get("policy") != policy:
        return {"status": "unknown", "reported_at": None, "last_low_at": None}
    current = "reported_low" if state["low"] else "no_low_warning"
    return {"status": current if 0 <= now - state["reported_at"] <= policy["fresh_s"] else "unknown",
            "reported_at": state["reported_at"], "last_low_at": state.get("last_low_at")}


def _publish_and_clear(path, rows, device, entry):
    """Send `entry`'s pending low-battery event and save the entry without it. In the database both commit together
    (T05-4); in the files the event goes first, and a stop before the save is caught by the look-up in `_publish`."""
    with (moved_store.write() if moved_store.in_database("O11") else contextlib.nullcontext()):
        _publish(entry["pending"])
        entry.pop("pending")
        rows[device] = entry
        _save(path, rows, device)


def ingest(device, payload, *, now=None):
    """Only the authenticated station's explicitly enrolled local detector may report a binary flag."""
    with observations._LOCK:
        if demo.is_on() or "environment_monitoring" not in modules.enabled(config.load()):
            raise IngressDenied()
        versions = observations._bindings().get(device, [])
        binding = versions[-1] if versions else {}
        policy = binding.get("battery")
        if not policy:
            raise IngressDenied()
        if not isinstance(payload, dict) or set(payload) != {"epoch", "firmware", "sequence", "sample_age_s", "low"}:
            raise ValueError("Invalid detector report")
        observations.check_identity(binding, payload, "Detector enrollment changed")
        low, seq = payload["low"], payload["sequence"]
        age = observations._number(payload["sample_age_s"])
        if type(low) is not int or low not in (0, 1) or type(seq) is not int or not 0 <= seq < 2**63 or not 0 <= age <= policy["fresh_s"]:
            raise ValueError("Invalid or expired detector report")
        now = time.time() if now is None else now
        reported = now - age
        if reported < observations.parse_utc(binding["effective_at"]).timestamp():
            raise ValueError("Detector report predates its configuration")
        path = _path()
        with snapshot_lock(path, code="O11"):
            rows = _rows(path)
            row = rows.get(device, {})
            if row.get("epoch") != binding["epoch"] or row.get("policy") != policy:
                row = {}
            if row.get("pending"):
                _publish_and_clear(path, rows, device, row)
            if seq <= row.get("sequence", -1) or reported < row.get("reported_at", 0):
                return 0
            update = {"sequence": seq, "epoch": binding["epoch"], "low": bool(low), "reported_at": reported,
                      "policy": policy, "last_low_at": reported if low else row.get("last_low_at")}
            if low and not row.get("low"):
                update["pending"] = hashlib.sha256(f"{device}:{binding['epoch']}:{seq}".encode()).hexdigest()[:32]
            rows[device] = update
            _save(path, rows, device)
            if update.get("pending"):
                _publish_and_clear(path, rows, device, update)
            return 1



def _publish(incident):
    # A crash after event persistence but before the state checkpoint can replay this episode.
    if events.read(kinds=[KIND], subject="hub:" + incident, limit=1)["events"]:
        return
    if event_sink.emit_stored(KIND, {"type": "hub", "id": incident}, {}) is None:
        raise ValueError("Battery warning could not be recorded")
