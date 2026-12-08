"""Fresh printer evidence for material coverage through the ordinary Hub route."""
import threading
import time
from types import SimpleNamespace

import httpx
from starlette.testclient import TestClient

from spoolwarden.bridge import connection, layout
from spoolwarden.inventory import readiness_slots
from fakes.workshop_hub import hub_app  # noqa: F401 -- disposable inventory authority and guarded Hub
from test_setup_page import CODE, FakeManager


def test_guarded_coverage_checks_actual_ams_tag_report(hub_app, spoolman_url, monkeypatch):
    product = httpx.get(spoolman_url + "/api/v1/filament").json()[0]
    stock = httpx.post(spoolman_url + "/api/v1/spool", json={"filament_id": product["id"], "remaining_weight": 300,
                      "extra": {"nfc_id": '"aa:bb:cc:dd"'}}).json()
    tray = {"id": "0", "tag_uid": "AABBCCDD", "tray_type": "PLA"}
    raw = {"ams": {"tray_exist_bits": "1", "ams": [{"id": "0", "tray": [tray]}]}}
    label = layout.build(raw, "X1C").units[0].slots[0].label
    conn = SimpleNamespace(state="connected", model="X1C", _changed=threading.Condition())
    conn.request_pushall = lambda: setattr(conn, "_tag_report", (time.time(), raw))
    provider = SimpleNamespace(_conn=lambda pid: conn)
    provider.readiness_slots = lambda pid, url: connection.Manager.readiness_slots(provider, pid, url)
    monkeypatch.setattr(FakeManager, "provider_for", lambda self, family: provider if family == "bambu" else None, raising=False)
    base = "/setup/api/spools/advice"
    with TestClient(hub_app[0], base_url="https://127.0.0.1", client=("127.0.0.1", 50000)) as hub:
        assert hub.get(base + "/printers").status_code == 403
        hub.headers.update({"X-Setup-Code": CODE})
        printer = hub.get(base + "/printers").json()["printers"][0]
        assert printer["name"] == "Workshop X1"
        tool = {"filament_id": product["id"], "part_g": 100, "fixed_purge_g": 0, "purge_per_copy_g": 0,
                "support_per_copy_g": 0, "profile_confirmed": True, "require_loaded": True, "slot": label}
        body = {"authority": hub.get(base).json()["authority"], "printer": printer["id"], "tools": [tool]}
        def coverage():
            reply = hub.post(base + "/coverage", json=body, headers={"Origin": "https://127.0.0.1"})
            assert reply.status_code == 200, reply.text
            return reply.json()
        report = coverage()
        assert report["slot_source"] == "reported" and report["tools"][0]["loaded"] == [stock["id"]]
        assert report["copies"] == 3
        tool["slot"] = "another slot"
        assert coverage()["copies"] is None
        tool["slot"] = label
        conn.state = "offline"
        body["loaded"] = {str(stock["id"]): label}
        report = coverage()
        assert report["slot_source"] == "unknown" and report["copies"] is None


def test_source_rejects_stale_conflicting_and_invisible_identities(monkeypatch):
    observed = []
    provider = SimpleNamespace(readiness_slots=lambda pid, url: observed)
    dispatcher = SimpleNamespace(provider_for=lambda family: provider)
    monkeypatch.setattr(readiness_slots, "choices", lambda _: {"p": SimpleNamespace(family="klipper")})
    def read():
        return readiness_slots.read(dispatcher, "p", {"spoolman_url": "http://stock"}, [], [{"id": 2}])
    observed.append({"label": "T0", "spool_id": 2, "observed": time.time() - 45})
    assert read() == ({}, "unknown")
    observed[0]["observed"] = time.time()
    assert read() == ({2: "T0"}, "reported")
    observed.append({"label": "T0", "spool_id": 3, "observed": time.time()})
    assert read() == ({}, "reported")
    observed.pop(0)
    assert read() == ({}, "reported")


def test_moonraker_active_spool_requires_connected_matching_inventory_endpoint():
    from spoolwarden.bridge.klipper import adapters, hardware, manager
    endpoint = "http://192.0.2.14:7912/workshop"
    client = SimpleNamespace(server_config=lambda: {"spoolman": {"server": endpoint}}, spool_id=lambda: 21,
                             spoolman_status=lambda: {"spoolman_connected": True},
                             query=lambda wanted: {"print_stats": {"state": "standby"}})
    conn = SimpleNamespace(client=client, effective_state=lambda: "connected", p=SimpleNamespace(host="192.0.2.20"),
                           sub=SimpleNamespace(connected=True, objects={"print_stats": ["state"]}))
    provider = SimpleNamespace(_conn=lambda pid: conn, reporting_url=lambda url: url,
                               hw=hardware.load, slot_map=lambda pid: {},
                               model=lambda pid: (hardware.GENERIC, None, adapters.get("single")))
    def report(url):
        return manager.KlipperFamily.readiness_slots(provider, "klipper", url)
    assert report(endpoint)[0]["spool_id"] == 21
    assert report(endpoint)[0]["label"] == "T0"
    assert report(endpoint + "/another") is None
    assert report(endpoint.replace("7912", "7913")) is None
    client.spoolman_status = lambda: {"spoolman_connected": False}
    assert report(endpoint) is None



def test_guarded_coverage_rejects_zero_part_demand_in_multi_tool_request(hub_app, spoolman_url):
    product = httpx.get(spoolman_url + "/api/v1/filament").raise_for_status().json()[0]
    base = "/setup/api/spools/advice"
    with TestClient(hub_app[0], base_url="https://127.0.0.1", client=("127.0.0.1", 50000)) as hub:
        hub.headers.update({"X-Setup-Code": CODE, "Origin": "https://127.0.0.1"})
        authority = hub.get(base).raise_for_status().json()["authority"]
        tool = {"filament_id": product["id"], "part_g": 10, "fixed_purge_g": 0,
                "purge_per_copy_g": 0, "support_per_copy_g": 0, "profile_confirmed": True}
        body = {"authority": authority, "tools": [tool]}
        valid = hub.post(base + "/coverage", json=body)
        assert valid.status_code == 200, valid.text
        for unit in ("part_g", "part_mm"):
            zero = {k: v for k, v in tool.items() if k != "part_g"}
            zero[unit] = 0
            invalid = hub.post(base + "/coverage", json={**body, "tools": [tool, zero]})
            assert invalid.status_code == 400, invalid.text
            assert "positive part demand" in invalid.json()["error"]
            assert "copies" not in invalid.json()
