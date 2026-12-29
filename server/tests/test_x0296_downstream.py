"""Observe supplied complete reports through Fleet and the first GET/SSE snapshots."""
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

from spoolwarden import elapsed
from spoolwarden.bridge import provider_status, registry
from spoolwarden.enterprise.store.repos.production_gateway_status import Binding
from spoolwarden.plugins.print_management import fleet
from spoolwarden.plugins.print_management.gateway_status import StatusBroker


@pytest.fixture
def stream(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(fleet, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(elapsed, "seconds", lambda: clock[0])
    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: {"modules": {"printers": True}})
    record = registry.Printer(serial="fixture", family="bambu", configured=True)
    monkeypatch.setattr(registry, "load", lambda: {"fixture": record})
    raw = {"updated": 100.0, "gcode_state": "RUNNING", "session": "a" * 32}
    provider = SimpleNamespace(state=lambda pid: "connected", production_status=lambda pid: raw)
    reader = fleet.FleetObservations(SimpleNamespace(
        family_of=lambda pid, missing: "bambu", provider_for=lambda family: provider))
    broker = StatusBroker(now=lambda: clock[0])
    binding = Binding(EP, 1, "fixture", 1, "store", ("operator", 1), 1, None)
    proof = (b"fixture", "owner")

    return raw, reader, broker, binding, proof


def test_supplied_projection(stream, monkeypatch):
    raw, reader, broker, binding, proof = stream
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

    async def snapshots():
        status = await read("/status")
        reply = await read("/events")
        assert status.status_code == reply.status_code == 200
        assert reply.media_type == "text/event-stream"
        try:
            record = await anext(reply.body_iterator)
            assert b"event: snapshot\n" in record
            frame = json.loads(record.split(b"data: ",1)[1])
            return status.body, frame
        finally:
            await reply.body_iterator.aclose()
            broker.release(proof[1])

    # Each row is an independent complete input to the same live session. No device deltas.
    missing = object()
    rows = [
        ("initial-omitted", 212.5, 61, missing, missing),
        ("both", 212.5, 61, 230, 65),
        ("nozzle-only-change", 212.5, 61, 215, 65),
        ("bed-only-change", 212.5, 61, 215, 55),
        ("zero", 212.5, 61, 0, 0),
        ("null", 212.5, 61, None, None),
        ("omitted", 212.5, 61, missing, missing),
        ("zero-null", 212.5, 61, 0, None),
        ("omitted-zero", 212.5, 61, missing, 0),
        ("targets-without-current", missing, None, 210, 60),
        ("zero-current", 0, 0, 208, 45),
    ]
    def sensor(current, target):
        return {k:v for k,v in (("current", current), ("target", target)) if v is not missing}

    differences = []
    for label, nc, bc, nt, bt in rows:
        raw["temps"] = {"nozzle":[sensor(nc, nt)], "bed":sensor(bc, bt), "chamber":{"current":34}}
        normalized = provider_status.normalize(raw)["temps"]
        obs = reader.observe("fixture", generation=1)
        broker.publish("fixture", "store", "collector", 1, obs)
        body, sse = asyncio.run(snapshots())
        get = json.loads(body)
        mapped = {k: map_gateway_status(v)["print"] for k,v in (("get",get),("sse",sse))}
        print("SAMPLE "+json.dumps(dict(label=label, supplied=raw["temps"], normalized=normalized,
                                      fleet=asdict(obs), get=get, sse=sse, mapped=mapped),sort_keys=True),flush=True)
        assert obs.reported_at == 100 and obs.connectivity == "online"
        for name, current, target in (("nozzle",nc,nt), ("bed",bc,bt)):
            normal = normalized[name][0] if name == "nozzle" else normalized[name]
            reading = None if current is missing else current
            assert normal == {"current":reading,"target":None if target is missing else target}
            assert obs.temperatures[0 if name=="nozzle" else 1] == reading
            for path,frame in (("get",get), ("sse",sse)):
                assert frame["temperatures_c"][name] == reading
                if reading is None:
                    assert frame["null_reasons"]["temperatures_c."+name] == "not_reported"
                assert mapped[path][name+"_temper"] == reading
                if type(target) in (float,int):
                    actual = mapped[path][name+"_target_temper"]
                    if actual != target:
                        differences.append((label,path,name,target,actual))
    print("MISMATCHES "+json.dumps(differences),flush=True)
    assert not differences, "Supplied targets lost on projection"