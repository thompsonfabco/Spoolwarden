"""Enrollment, historical calibration and same-observation environmental derivations."""
from __future__ import annotations

import math
import re
import threading
import uuid

from ... import config, datastore_mode, demo, moved_store, operational_state
from ...enterprise.store.repos import operations_b
from ...iso_time import parse_utc, utc_now
from .manual import SessionConflict
from .metrics import METRIC

_LOCK = threading.RLock()  # Keep calibration changes and normalized sample admission in revision order.


def _state():
    return demo.where(config.paths().state / "environment/sensors.json", "environment/sensors.json")


def _number(value):
    if type(value) not in (int, float) or abs(value) > 10**100 or not math.isfinite(value):
        raise ValueError("A finite numeric value is required")
    return value


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 120 or not value.isprintable():
        raise ValueError("Invalid " + field)
    return value.strip()


def _bindings():
    if moved_store.in_database("O10"):
        with moved_store.read() as tx:
            return operations_b.bindings(tx)
    path = _state()
    datastore_mode.guard_store("O10", path)
    return operational_state.read(path, {})


def _write_bindings(data, device, check=None, event=None):
    """Save `data`, in which one version was just added to `device`. `check(tx)` (PostgreSQL) runs first inside the
    write transaction and raises when the change may no longer be made. `event()` reports the change: in PostgreSQL
    inside the same transaction (T05-4), in the files after the write."""
    if moved_store.in_database("O10"):
        operations_b.bounded(data)
        with moved_store.write() as tx:
            if check is not None:
                check(tx)
            operations_b.add_binding(tx, data[device][-1])
            if event is not None:
                event()
        return
    path = _state()
    datastore_mode.guard_store("O10", path)
    operational_state.write(path, data)
    if event is not None:
        event()


def station_enrollment(device):
    from ... import modules
    if not device or demo.is_on() or "environment_monitoring" not in modules.enabled(config.load()):
        return None
    with _LOCK:
        rows = _bindings().get(device, [])
        return rows[-1]["epoch"] if rows else None


_HELLO_LOCK = threading.Lock()  # Keep accepted pairing updates and sensor revisions in the same order.


def record_hello(device, told):
    """Finish an authenticated check-in before the next one can replace its proof."""
    from ... import pairing

    if not any(told.values()):
        return True, station_enrollment(device)
    with _HELLO_LOCK:
        if not pairing.record_station_hello(device, told["fp"], told["port"], told["version"], told["plain"]):
            return False, None
        return True, _station_hello_enrollment(device, told["version"])


def _station_hello_enrollment(device, version):
    """Apply an authenticated station hello without rotating the sensor or its history."""
    from ... import event_sink, modules

    if not isinstance(version, str) or len(version) > 40 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", version):
        return station_enrollment(device)
    if not device or demo.is_on() or "environment_monitoring" not in modules.enabled(config.load()):
        return None
    with event_sink.held(), _LOCK:
        data = _bindings()
        versions = data.get(device)
        if not versions:
            return None
        prior = versions[-1]
        if prior["firmware"] != version:
            revision = len(versions) + 1
            versions.append({**prior, "firmware": version, "revision": revision, "effective_at": utc_now().isoformat()})
            actor = {"type": "device", "id": device}
            _write_bindings(data, device, event=lambda: event_sink.emit("settings.changed", actor, {
                "group": "environment_monitoring",
                "changes": f"Station firmware {prior['firmware']} -> {version}, revision {revision}",
            }, actor=actor))
        return prior["epoch"]


def bindings(scope):
    with _LOCK:
        return [row for versions in _bindings().values() for row in versions if row["scope"] == scope]


def binding_view(scope):
    """Take one snapshot of visible bindings, stations enrolled elsewhere, and shared history."""
    with _LOCK:
        devices = _bindings()
    visible, foreign_active, mixed = [], set(), set()
    for device, versions in devices.items():
        if not versions:
            continue
        scoped = [row for row in versions if row["scope"] == scope]
        visible.extend(scoped)
        if versions[-1]["scope"] != scope:
            foreign_active.add(device)
        if scoped and len(scoped) != len(versions):
            mixed.add(device)
    return visible, foreign_active, mixed


def scoped_evidence(samples, scoped_bindings):
    """Limit evidence to the exact owned device, enrollment epoch, and calibration revision."""
    owned = {(row["device"], row["epoch"], row["revision"]) for row in scoped_bindings}
    return [row for row in samples if (row.get("receiver"), row.get("epoch"), row.get("binding_revision")) in owned]


def _calibration(body, now):
    temp_offset = _number(body.get("temperature_offset_c", 0))
    rh_offset = _number(body.get("humidity_offset_pct", 0))
    tmin, tmax, hmin, hmax = [_number(body.get(k)) for k in ("min_c", "max_c", "min_rh", "max_rh")]
    if not -50 <= tmin < tmax <= 150 or not 0 <= hmin < hmax <= 100:
        raise ValueError("Invalid calibration range")
    stamp = parse_utc(body.get("calibrated_at"))
    if not stamp or stamp > now:
        raise ValueError("Invalid calibration date")
    return {"temperature_offset_c": temp_offset, "humidity_offset_pct": rh_offset, "min_c": tmin,
            "max_c": tmax, "min_rh": hmin, "max_rh": hmax, "calibrated_at": stamp.isoformat()}


class NotAStation(ValueError):
    """The device is not, or no longer, a paired station, read inside the write that would bind it."""


def _still_a_station(device):
    """The check of `enroll` and `transfer` made again inside their write (T05-3): the station is still paired, read
    in that transaction and held until it ends, so a station unpaired after the caller's list was read gets no
    binding. The key (device, revision) already refuses a second writer, whatever its scope."""
    def check(tx):
        from ... import pairing
        d = pairing.paired_in(tx, device)
        if d is None or pairing.device_type(d) != "station":
            raise NotAStation("Choose a paired station")
    return check


def enroll(device, scope, body, paired_ids, *, now=None):
    """Provision a paired station's own local sensor. Forwarded radio sources need a separate qualified adapter."""
    if device not in paired_ids:
        raise ValueError("Choose a paired station")
    now = utc_now(now)
    model = body.get("model")
    if model not in ("AHT20", "BME280"):
        raise ValueError("Unsupported direct station sensor")
    location, firmware = _text(body.get("location"), "location"), _text(body.get("firmware"), "firmware")
    ref = _text(body.get("reference"), "calibration reference")
    from . import battery
    detector = battery.settings(body)
    switch = body.get("contact", "")
    if switch != "":
        switch = _text(switch, "contact switch reference")
    calibration = _calibration(body, now)
    with _LOCK:
        data = _bindings()
        if device not in data and len(data) >= 256:
            raise ValueError("Maximum sensor enrollment count reached")
        versions = data.setdefault(device, [])
        prior = versions[-1] if versions else None
        if prior and prior["scope"] != scope:
            raise SessionConflict("Station already enrolled by another resource scope")
        if type(body.get("revision")) is not int or body["revision"] != len(versions):
            raise SessionConflict("Sensor enrollment changed")
        if prior and firmware != prior["firmware"]:
            raise SessionConflict("Station firmware changed. Reload the sensor settings.")
        new_epoch = not prior or body.get("reenroll") is True
        if prior and model != prior["model"] and not new_epoch:
            raise ValueError("A replacement sensor requires re-enrollment")
        row = {"device": device, "scope": scope, "model": model, "location": location, "firmware": firmware,
               "reference": ref, "battery": detector, "contact": switch, "calibration": calibration, "effective_at": now.isoformat(),
               "revision": len(versions) + 1, "epoch": str(uuid.uuid4()) if new_epoch else prior["epoch"]}
        if not new_epoch:
            # A date input round-trips only the day, not the original calibration time.
            stamp = prior["calibration"]["calibrated_at"]
            if body["calibrated_at"] == stamp[:10]:
                calibration["calibrated_at"] = stamp
            if all(prior.get(k) == v for k, v in row.items() if k not in ("revision", "effective_at")):
                return prior
        versions.append(row)
        _write_bindings(data, device, _still_a_station(device))
        return row


def transfer(device, epoch, revision, target, actor):
    """Rotate the live workshop enrollment without reassigning historical evidence."""
    from ... import event_sink

    with event_sink.held(), _LOCK:
        data = _bindings()
        versions = data.get(device)
        if not versions or versions[-1]["scope"] != "workshop":
            raise SessionConflict("No current workshop enrollment")
        prior = versions[-1]
        if type(revision) is not int or revision != prior["revision"] or epoch != prior["epoch"]:
            raise SessionConflict("Sensor enrollment changed")
        row = {**prior, "scope": "user:" + target, "epoch": str(uuid.uuid4()),
               "revision": revision + 1, "effective_at": utc_now().isoformat()}
        versions.append(row)
        _write_bindings(data, device, _still_a_station(device), event=lambda: event_sink.emit(
            "settings.changed", {"type": "device", "id": device}, {
                "group": "environment_monitoring",
                "changes": f"Sensor transfer workshop -> {row['scope']}, revision {revision} -> {row['revision']}",
            }, actor={"type": "user", "id": actor}))
        return row


def derive(temp_c, rh, quality):
    result = {"dewpoint_c": None, "absolute_humidity_g_m3": None}
    if quality != "valid" or not 0 <= temp_c <= 60 or not 0 < rh <= 100:
        return result
    factor = 17.62 * temp_c / (243.12 + temp_c)
    gamma = math.log(rh / 100) + factor
    return {"dewpoint_c": round(243.12 * gamma / (17.62 - gamma), 4),
            "absolute_humidity_g_m3": round(216.7 * 6.112 * math.exp(factor) * rh / 100 / (temp_c + 273.15), 4)}


def check_identity(binding, payload, message):
    """Refuse a report whose epoch or firmware differs from the enrolled sensor, with a typed reason."""
    from ...telemetry_ingress import IngressConflict
    if payload["epoch"] != binding["epoch"]:
        raise IngressConflict("sensor_identity_changed", message)
    if payload["firmware"] != binding["firmware"]:
        raise IngressConflict("firmware_changed", message)


def normalize(binding, payload, *, received):
    allowed = {"epoch", "sequence", "temperature_c", "humidity_pct", "sample_age_s", "quality", "firmware"}
    if not isinstance(payload, dict) or set(payload) != allowed:
        raise ValueError("Invalid environmental observation")
    check_identity(binding, payload, "Sensor identity or firmware changed")
    seq = payload["sequence"]
    if type(seq) is not int or not 0 <= seq < 2**63:
        raise ValueError("Invalid environmental observation sequence")
    age = _number(payload["sample_age_s"])
    raw_t, raw_rh = _number(payload["temperature_c"]), _number(payload["humidity_pct"])
    if not 0 <= age <= 86400 or not -50 <= raw_t <= 150 or not 0 <= raw_rh <= 100:
        raise ValueError("Raw sample outside station sensor bounds")
    quality = payload["quality"]
    if quality not in ("valid", "crc_error", "heated", "recovering", "unverified", "clipped"):
        raise ValueError("Unknown sensor quality")
    c = binding["calibration"]
    temp = raw_t + c["temperature_offset_c"]
    rh = raw_rh + c["humidity_offset_pct"]
    if quality == "valid":
        if age > 60:
            quality = "stale"
        elif received - age < parse_utc(binding["effective_at"]).timestamp():
            quality = "binding_transition"
        elif raw_rh in (0, 100):
            quality = "boundary"
        elif not (c["min_c"] <= raw_t <= c["max_c"] and c["min_rh"] <= raw_rh <= c["max_rh"]
                  and c["min_c"] <= temp <= c["max_c"] and c["min_rh"] <= rh <= c["max_rh"]):
            quality = "outside_calibration"
    return {"version": 1, "receiver": binding["device"], "sensor_model": binding["model"], "transport": "paired_station",
            "sensor_firmware": binding["firmware"], "location": binding["location"], "binding_revision": binding["revision"],
            "calibration_revision": binding["revision"], "sample_age_s": age, "observed_at_estimate": received - age,
            "time_basis": "receipt_minus_reported_age", "raw_temperature_c": raw_t, "raw_humidity_pct": raw_rh,
            "temperature_c": temp if quality == "valid" else None, "humidity_pct": rh if quality == "valid" else None,
            "quality": quality, **derive(temp, rh, quality)}


def ingest(device, payload, history):
    from ... import modules
    from ...telemetry_ingress import IngressDenied
    import time
    with _LOCK:
        if demo.is_on() or "environment_monitoring" not in modules.enabled(config.load()):
            raise IngressDenied()
        versions = _bindings().get(device)
        if not versions:
            raise IngressDenied()
        binding = versions[-1]
        metadata = normalize(binding, payload, received=time.time())
        from ...inventory_identity import authority_id
        from . import policies
        try:
            authority = authority_id(config.load())
        except (ValueError, KeyError):
            authority = None
        metadata["policy_authority"] = authority
        metadata["policy_revision"] = policies._load(policies.path_for(binding["scope"], authority))["revision"] if authority else None
        return history.record_observation(METRIC, "station:" + device, metadata["raw_humidity_pct"], metadata,
                                          epoch=binding["epoch"], sequence=payload["sequence"],
                                          aggregate_value=metadata.get("humidity_pct"), retain_projection=True)
