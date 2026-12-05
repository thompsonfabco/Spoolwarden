"""Decode a captured source fixture without publishing telemetry or qualifying a physical device."""
from __future__ import annotations

import argparse
import json


def _crc(word):
    crc = 0xff
    for value in word:
        crc ^= value
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 0x80 else 0)) & 0xff
    return crc


def decode_sht40(frame, heater="unknown"):
    if type(frame) is not bytes or len(frame) != 6 or heater not in ("off", "heated", "recovering", "unknown"):
        raise ValueError("Expected one six-byte SHT4x frame and a heater state")
    t_word, rh_word = frame[:2], frame[3:5]
    result = {"frame_hex": frame.hex(), "temperature_c": None, "raw_humidity_pct": None,
              "display_humidity_pct": None, "quality": "crc_error", "heater": heater}
    result["temperature_crc_ok"] = _crc(t_word) == frame[2]
    result["humidity_crc_ok"] = _crc(rh_word) == frame[5]
    if not (result["temperature_crc_ok"] and result["humidity_crc_ok"]):
        return result
    temp = -45 + 175 * int.from_bytes(t_word, "big") / 65535
    rh = -6 + 125 * int.from_bytes(rh_word, "big") / 65535
    quality = "boundary_uncertain" if not 0 < rh < 100 else ("unchecked_calibration" if heater == "off" else heater)
    return {**result, "temperature_c": temp, "raw_humidity_pct": rh, "display_humidity_pct": max(0, min(100, rh)),
            "quality": quality}


def decode_battery(obj):
    if type(obj) is not bytes or len(obj) != 2 or obj[0] != 0x15 or obj[1] not in (0, 1):
        raise ValueError("Expected a BTHome binary battery-low object")
    return "reported_low" if obj[1] else "no_low_warning"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sht40", metavar="FRAME_HEX")
    group.add_argument("--battery", metavar="OBJECT_HEX")
    group.add_argument("--radio-capture", metavar="JSON_FILE")
    parser.add_argument("--heater", choices=("off", "heated", "recovering", "unknown"), default="unknown")
    args = parser.parse_args()
    try:
        if args.radio_capture:
            from pathlib import Path
            from .radio_fixture import inspect_capture
            with Path(args.radio_capture).open("rb") as capture:
                data = capture.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Capture exceeds 2 MB")
            trace = json.loads(data)
            value = inspect_capture(trace["records"], address=bytes.fromhex(trace["address"]),
                                    key=bytes.fromhex(trace["fixture_key"]) if "fixture_key" in trace else None,
                                    counter_floor=trace.get("counter_floor"))
        else:
            value = (decode_sht40(bytes.fromhex(args.sht40), args.heater) if args.sht40 is not None else
                 {"battery_status": decode_battery(bytes.fromhex(args.battery))})
    except (ValueError, OSError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(value, allow_nan=False))


if __name__ == "__main__":
    main()
