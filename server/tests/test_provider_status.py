"""Extension printer status uses a bounded normalized read contract."""
from types import SimpleNamespace

from filament_kit import demo
from filament_kit.bridge import family, registry
from filament_kit.bridge.provider_status import normalize


def test_extension_status_drops_native_fields_and_invalid_values(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(registry, "load", lambda: {"p": SimpleNamespace(family="extra")})
    provider = SimpleNamespace(state=lambda pid: "connected",
        status=lambda pid: {"gcode_state": "RUNNING", "percent": 42, "access_code": "private",
                            "remaining_min": float("inf"), "job": "sample",
                            "temps": {"nozzle": [{"current": 210, "target": 215, "token": "private"}]}})
    printers = family.Printers(providers={"extra": provider})
    status = printers.status("p")
    assert printers.state("p") == "connected"
    assert status["percent"] == 42 and status["remaining_min"] is None
    assert status["temps"]["nozzle"] == [{"current": 210, "target": 215}]
    assert "private" not in str(status)
    assert status["ams"] == [] and status["auto"] is None
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert printers.status("p") is None


def test_invalid_status_values_are_not_coerced():
    status = normalize({"gcode_state": [], "percent": True, "eta": "not a date",
                        "layer": -1, "temps": {"nozzle": [{}]}})
    assert status["gcode_state"] == "UNKNOWN"
    assert status["percent"] is None and status["layer"] is None and status["eta"] is None
    assert status["temps"]["nozzle"] == []
