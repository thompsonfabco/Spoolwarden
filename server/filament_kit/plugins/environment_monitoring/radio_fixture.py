"""Inspect a bounded capture of service data from one identified fixture transmitter."""
from __future__ import annotations

import math

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESCCM


def _measurements(data):
    fields = {}
    names = {0: ("packet_id", 1), 2: ("temperature_c", 2), 3: ("humidity_pct", 2), 21: ("battery_low", 1)}
    previous = -1
    while data:
        kind = data[0]
        if kind not in names or kind <= previous:
            raise ValueError("Unsupported, repeated or unordered measurement")
        name, width = names[kind]
        if len(data) < width + 1:
            raise ValueError("Incomplete measurement")
        value = int.from_bytes(data[1:width + 1], "little", signed=kind == 2)
        if (kind == 21 and value > 1) or (kind == 3 and value > 10000):
            raise ValueError("Invalid measurement value")
        fields[name] = bool(value) if kind == 21 else value / 100 if kind in (2, 3) else value
        previous, data = kind, data[width + 1:]
    if not fields.keys() - {"packet_id"}:
        raise ValueError("Missing measurement")
    return fields


def inspect_capture(records, *, address, key=None, counter_floor=None):
    """Trace one enrollment in capture order. The caller supplies its last trusted encrypted counter."""
    if not isinstance(records, list) or len(records) > 4096 or type(address) is not bytes or len(address) != 6:
        raise ValueError("Invalid capture or transmitter")
    encrypted = key is not None
    if encrypted and (type(key) is not bytes or len(key) != 16 or type(counter_floor) is not int
                      or not -1 <= counter_floor < 2**32):
        raise ValueError("An encrypted capture requires its enrollment key and prior counter")
    reports = []
    seen = {}  # Bounded one-byte packet IDs shared across receiver labels for this single transmitter.
    previous_at = -1
    for record in records:
        if not isinstance(record, dict) or set(record) != {"address", "receiver", "received_s", "service_hex"}:
            raise ValueError("Invalid capture record")
        if not isinstance(record["receiver"], str) or not 0 < len(record["receiver"]) <= 128:
            raise ValueError("Missing capture receiver")
        at = record["received_s"]
        if type(at) not in (int, float) or not 0 <= at <= 2**53 or not math.isfinite(at) or at < previous_at:
            raise ValueError("Expected ordered receiver times")
        previous_at = at
        if record["address"] != address.hex() or not isinstance(record["service_hex"], str) or len(record["service_hex"]) > 510:
            raise ValueError("Unexpected transmitter or oversized frame")
        frame = bytes.fromhex(record["service_hex"])
        if len(frame) < 4 or frame[:2] != bytes.fromhex("d2fc") or frame[2] not in (64, 65, 68, 69):
            raise ValueError("Unexpected BTHome service header")
        if bool(frame[2] & 1) != encrypted:
            raise ValueError("Enrollment mode mismatch")
        counter = None
        data = frame[3:]
        if encrypted:
            if len(data) < 10:
                raise ValueError("Incomplete encrypted frame")
            encoded = data[-8:-4]
            counter = int.from_bytes(encoded, "little")
            try:
                data = AESCCM(key, tag_length=4).decrypt(address + frame[:3] + encoded, data[:-8] + data[-4:], None)
            except InvalidTag:
                raise ValueError("Unverified frame") from None
            if counter <= counter_floor:
                reports.append({"status": "repeated_or_older_counter", "receiver": record["receiver"]})
                continue
            counter_floor = counter
        fields = _measurements(data)
        pid = fields.get("packet_id")
        if not encrypted and pid is not None:
            earlier = seen.get(pid)
            if earlier and at - earlier[0] <= 15:
                status = "repeated" if earlier[1] == data else "ambiguous_packet_id"
                reports.append({"status": status, "receiver": record["receiver"]})
                continue
            seen[pid] = (at, data)
        reports.append({"status": "captured", "receiver": record["receiver"], "received_s": at,
                        "measurement_time": None, "trust": "verified_mic" if encrypted else "public_broadcast",
                        "counter": counter, **fields})
    return {"reports": reports, "counter_floor": counter_floor}
