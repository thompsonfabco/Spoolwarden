import json

import httpx
import pytest

from spoolwarden import __main__ as hub, demo
from spoolwarden.bridge import family, onboarding, prusalink, registry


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


def test_fleet_routes_by_persisted_host(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    hosts = ["192.168.1.21", "192.168.1.22", "192.168.1.23"]
    entries = [{"host": host, "user": f"user{i}", "password": f"local{i}"}
               for i, host in enumerate(hosts)]
    monkeypatch.setenv("SPOOLWARDEN_PRUSA_PRINTERS", json.dumps(entries))
    serials = ["CORE001", "CORE002"]
    writes = []

    def device(request):
        i = hosts.index(request.url.host)
        if i == 2:
            raise httpx.ConnectError("offline")
        auth = request.headers.get("Authorization", "")
        if not auth:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="Printer", nonce="123", qop="auth"'})
        assert f'username="user{i}"' in auth
        if request.method == "GET":
            data = {"/api/version": {"printer": "8.1.0"}, "/api/v1/info": {"serial": serials[i]},
                    "/api/v1/status": {"printer": {"state": ["PRINTING", "PAUSED"][i]}, "job": {"id": 10 + i}}}
            return httpx.Response(200, json=data[request.url.path])
        writes.append((i, request.method, request.url.path))
        return httpx.Response(204)

    def fresh_provider():
        fleet = prusalink.configured(None, {})
        for printer in fleet.by_host.values():
            printer._transport = httpx.MockTransport(device)
        return fleet

    printers = family.Printers(providers={"prusa": fresh_provider()})
    assert [row["id"] for row in onboarding.discover(printers, "prusa")] == serials
    for pid in serials:
        onboarding.onboard(printers, "prusa", pid)
    fleet = fresh_provider()
    printers = family.Printers(providers={"prusa": fleet})
    for pid, state, action in zip(serials, ("RUNNING", "PAUSE"), ("pause", "resume")):
        assert printers.status(pid)["gcode_state"] == state
        assert printers.command(pid, action)["ok"]
    assert writes == [(0, "PUT", "/api/v1/job/10/pause"), (1, "PUT", "/api/v1/job/11/resume")]
    serials[1] = serials[0]
    assert fleet.discover() == []
    with pytest.raises(ValueError, match="ambiguous"):
        fleet.onboard(serials[0])
    with pytest.raises(family.NotSupported):
        printers.command("CORE002", "stop")
    assert len(writes) == 2
