"""The selected radio capture profile preserves observation uncertainty across duplicate receivers."""
import pytest

from spoolwarden.plugins.environment_monitoring.radio_fixture import inspect_capture


def captured(data, seconds=0, receiver="workbench"):
    return {"address": "5448e68f80a5", "received_s": seconds, "receiver": receiver, "service_hex": data}


def test_public_wrap_duplicate_missing_binary_and_receiver_restart():
    address = bytes.fromhex("5448e68f80a5")
    one = "d2fc4000ff02c40903bf131500"
    two = "d2fc40000002c40903bf13"
    rows = [captured(one), captured(one, 1, "second"), captured(two, 2, "second"), captured(one, 3),
            captured(one, 40)]
    reports = inspect_capture(rows, address=address)["reports"]
    assert [r["status"] for r in reports] == ["captured", "repeated", "captured", "repeated", "captured"]
    assert reports[0]["packet_id"] == 255 and reports[2]["packet_id"] == 0
    assert reports[0]["battery_low"] is False and "battery_low" not in reports[2]
    assert reports[0]["temperature_c"] == 25 and reports[0]["humidity_pct"] == 50.55
    assert reports[-1]["measurement_time"] is None and reports[-1]["trust"] == "public_broadcast"
    for bad in ("d2fc4002ca", "d2fc4070", "d2fc401502", "d2fc4003ffff"):
        with pytest.raises(ValueError):
            inspect_capture([captured(bad)], address=address)


def test_encrypted_reference_capture_restart_counter_and_mode():
    # Published BTHome v2 example vector from the protocol's encryption reference.
    frame = "d2fc41e445f3c9962b332211006c7c4519"
    options = {"address": bytes.fromhex("5448e68f80a5"), "key": bytes.fromhex("231d39c1d7cc1ab1aee224cd096db932")}
    first = inspect_capture([captured(frame)], **options, counter_floor=-1)
    assert first["reports"][0]["temperature_c"] == 25.06
    assert first["reports"][0]["trust"] == "verified_mic" and first["counter_floor"] == 1122867
    again = inspect_capture([captured(frame, 4, "restarted")], **options, counter_floor=first["counter_floor"])
    assert again["reports"] == [{"status": "repeated_or_older_counter", "receiver": "restarted"}]
    for bad in (frame[:-2] + "00", "d2fc4002c40903bf13"):
        with pytest.raises(ValueError):
            inspect_capture([captured(bad)], **options, counter_floor=-1)
