"""Joined Klipper subscription through one continuous stream per epoch."""
import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace
from pathlib import Path
import sys
import pytest
from starlette.requests import Request
from spoolwarden.plugins.print_management import gateway_status_api, service

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "clients/orca-spoolwarden-agent"))
try:


    from orca_spoolwarden_agent.status_map import map_gateway_status
finally:
    sys.path.pop(0)

EP = "00000000-0000-4000-8000-000000000001"  # endpoint id used by the fixtures
BASE = "/api/production/v1/gateway/endpoints/" + EP  # gateway endpoint URL prefix

from spoolwarden.bridge import provider_status, registry
from spoolwarden.enterprise.store.repos.production_gateway_status import Binding
from spoolwarden.plugins.print_management import fleet
from spoolwarden.plugins.print_management.gateway_status import StatusBroker


from spoolwarden.bridge import family
from spoolwarden.bridge.klipper import manager as klipper
from spoolwarden.bridge.klipper.adapters.happyhare import HappyHare
from test_print_management_fleet import enabled, bind

def test_joined(monkeypatch, enabled):
    clock = [100.0]
    timer = SimpleNamespace(time=lambda: clock[0])
    monkeypatch.setattr(klipper, "time", timer)
    monkeypatch.setattr(fleet, "time", timer)
    manager = klipper.KlipperFamily(None, mr_factory=lambda *a, **k: object())
    conn = klipper._Conn(manager, bind(monkeypatch, "klipper"))
    manager._conns["fixture"] = conn
    conn.state = "unknown_model"
    conn.sub = SimpleNamespace(connected=True, drops=0)
    monkeypatch.setattr(manager, "model", lambda pid: (None, None, HappyHare()))
    reader = family.Printers(klipper=manager).production_fleet
    broker = StatusBroker(now=timer.time)
    binding = Binding(EP, 1, "fixture", 1, "store", ("operator", 1), 1, None)
    proof = (b"fixture", "owner")
    api = gateway_status_api
    monkeypatch.setattr(api, "_authorized", lambda *a: (binding,None,None))
    monkeypatch.setattr(api, "_broker", lambda req: broker)
    monkeypatch.setattr(api, "_proof", lambda req: proof)
    monkeypatch.setattr(api, "_active_attempt", lambda *a: None)
    # enterprise tests that ran before in this process leave their own provider registered
    monkeypatch.setattr(api, "get_providers", lambda: SimpleNamespace(authorization=api.DefaultAuthorizationProvider()))

    async def read(path):
        req = Request(dict(type="http",method="GET",path=BASE+path,path_params={"id":EP},
                           headers=[],query_string=b""))
        req.state.token = "fixture"
        return await api.handle(req)

    async def exercise():
        stream = previous = None
        try:
            for now, delta, values, sequence, kind in [
                (100, {"print_stats":{"state":"printing"}, "virtual_sdcard":{"progress":0.4},
                       "extruder":{"temperature":212,"target":230}, "heater_bed":{"temperature":61,"target":65}}, (212,61,230,65),1,"snapshot"),
                (102, {"extruder":{"target":215}}, (212,61,215,65),2,"delta"),
                (103, {"extruder":{"target":215}}, (212,61,215,65),2,"heartbeat"),
                (104, {"heater_bed":{"target":0}}, (212,61,215,0),3,"delta"),
                (105, {"extruder":{"target":None}}, (212,61,None,0),4,"delta"),
                (114, {"extruder":{"target":0}, "heater_bed":{"target":50}}, (212,61,0,50),5,"delta"),
                # the job state is 16 s old and stale; the heater report of 114 keeps readings and targets
                (116, None, (212,61,0,50),6,"delta"),
                (117, {"print_stats":{"state":"printing"}}, (None,None,None,0),1,"reset"),
                (118, {"extruder":{"target":190}}, (None,None,190,0),2,"delta"),
            ]:
                clock[0] = float(now)
                if now == 117:
                    conn.sub.drops += 1
                    conn._on_status({"heater_bed":{"target":0}})
                    assert manager.production_status("fixture") is None
                if delta:
                    conn._on_status(delta)
                    raw = manager.production_status("fixture")
                    normal = provider_status.normalize(raw)
                    obs = reader.observe("fixture", generation=1)
                    broker.publish("fixture", "store", "collector", 1, obs)
                status = await read("/status")
                assert status.status_code == 200
                get = json.loads(status.body)
                if stream is None:
                    stream = await read("/events")
                    assert stream.status_code == 200
                packet = await asyncio.wait_for(anext(stream.body_iterator), 5)
                if kind == "reset":
                    assert packet.startswith(b"event: reset") and b"snapshot_required" in packet
                    assert previous["collector_epoch"] != get["collector_epoch"]
                    print("RESET",packet)
                    await stream.body_iterator.aclose()
                    broker.release(proof[1])
                    stream = await read("/events")
                    packet = await anext(stream.body_iterator)
                    kind = "snapshot"
                if kind == "heartbeat":
                    assert packet == b": heartbeat\n\n" and previous["cursor"] == get["cursor"]
                    sse = None
                else:
                    assert packet.splitlines()[:2] == [b"id: "+get["cursor"].encode(), b"event: "+kind.encode()]
                    sse = json.loads(packet.split(b"data: ",1)[1])
                    assert sse == {k:v for k,v in get.items() if k not in ("attempt","cursor")}
                mapped = [map_gateway_status(f)["print"] for f in (get,sse) if f is not None]
                print("JOIN",json.dumps(dict(now=now,delta=delta,raw=raw,normalized=normal["temps"],
                      fleet=asdict(obs),get=get,packet=packet.decode(),mapped=mapped)),flush=True)
                assert get["sequence"] == sequence
                assert get["age_ms"] == (now-(100 if now<117 else 117))*1000
                assert get["stale"] == (now == 116)
                if now >= 117:
                    assert get["progress_percent"] is None
                if delta:
                    assert obs.temperatures[:2] + obs.temperature_targets == values
                    assert obs.reported_at == (100 if now<117 else 117)
                for key, expected in zip(("nozzle","bed","nozzle_target","bed_target"),values):
                    assert get["temperatures_c"][key] == expected
                    reason = "stale" if now==116 else "not_reported"
                    assert get["null_reasons"].get("temperatures_c."+key) == (reason if expected is None else None)
                    for out in mapped:
                        # the agent passes on what the frame knows, stale or not; a live frame's unknown reading is 0
                        unknown = None if now==116 or "target" in key else 0
                        assert out[key+"_temper"] == (unknown if expected is None else expected)
                previous = get
        finally:
            if stream:
                await stream.body_iterator.aclose()
                broker.release(proof[1])
    asyncio.run(exercise())