import httpx
import pytest

from filament_kit import __main__ as hub, demo
from filament_kit.bridge import family, onboarding, prusalink, registry


def test_configured_core_one_l_through_printer_dispatch(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = {"modules": {"printers": True, "server": True}}
    monkeypatch.delenv("SPOOLWARDEN_PRUSA_HOST", raising=False)
    assert "prusa" not in hub.extra_printer_providers(None, cfg)
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_HOST", "192.168.1.9")
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_PASSWORD", "fixture-only")
    providers = hub.extra_printer_providers(None, cfg)
    printer = {"state": "PRINTING", "temp_nozzle": 216.5, "target_nozzle": 220, "temp_bed": 60}
    version = {"printer": "8.1.0"}
    info = {"serial": "CZPX123456789"}
    writes = []

    def device(request):
        assert request.url.host == "192.168.1.9"
        if not request.headers.get("authorization", "").startswith("Digest "):
            return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="Printer", nonce="123", qop="auth"'})
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(200, json={"/api/version": version, "/api/v1/info": info,
                                  "/api/v1/status": {"printer": printer, "job": {"id": 9, "progress": 44,
                                                                                "time_remaining": 121}}}[path])
        writes.append((request.method, path))
        return httpx.Response(204)

    providers["prusa"]._transport = httpx.MockTransport(device)
    printers = family.Printers(providers=providers)
    row, = onboarding.discover(printers, "prusa")
    pid = row["id"]
    record = onboarding.onboard(printers, "prusa", pid)
    assert record.family == "prusa" and record.model == "Prusa CORE One L" and not record.api_key
    assert registry.load()[pid].family == "prusa"
    status = printers.status(pid)
    assert status["gcode_state"] == "RUNNING" and status["percent"] == 44 and status["remaining_min"] == 3
    assert status["temps"]["nozzle"][0] == {"current": 216.5, "target": 220}
    assert printers.command(pid, "pause")["ok"]
    printer["state"] = "PAUSED"
    assert printers.command(pid, "resume")["ok"]
    assert printers.command(pid, "stop")["ok"]
    assert writes == [("PUT", "/api/v1/job/9/pause"), ("PUT", "/api/v1/job/9/resume"), ("DELETE", "/api/v1/job/9")]
    info["serial"] = "replaced"
    assert printers.extension_controls(pid) == ()
    version["printer"] = "7.1.0"
    assert onboarding.discover(printers, "prusa") == []
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert printers.extension_catalogue() == []


@pytest.mark.parametrize("host", ["127.0.0.1", "8.8.8.8", "192.168.1.1/path", "printer.local"])
def test_configured_destination_is_a_fixed_private_address(monkeypatch, host):
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_HOST", host)
    with pytest.raises(ValueError):
        prusalink.configured(None, {})
