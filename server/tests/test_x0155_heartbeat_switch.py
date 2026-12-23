"""RTA-X0155: a heartbeat the Hub admitted from the old sync PC, finished only after another PC took over, is refused
and does not replace the new PC's heartbeat."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, local
from test_x0158_pc_failure_views import state_dirs  # noqa: F401  (the state folders, for every test here)
from test_api_profiles import c, sm, token, auth, device_of, built, put_zip, zip_of, WAIT
from spoolwarden import cli, config
from spoolwarden.profiles import builds
from spoolwarden.api import create_app
from starlette.testclient import TestClient
import test_generate as TG

def test_admitted_heartbeat_after_switch(c, sm, monkeypatch):
    a = token()
    aid = device_of(a)
    first = built(c, a, sm)
    def receipt(who, stamp):
        assert c.get("/api/sync/build?stamp=" + stamp, headers=auth(who)).status_code == 200
        assert c.post("/api/sync/installed", json={"stamp":stamp}, headers=auth(who)).status_code == 200
    receipt(a, first)
    assert builds._installed()["device_id"] == aid
    path = config.paths().state / "profiles" / builds.HEARTBEAT
    admitted, release = Event(), Event()
    original, record_heartbeat = builds.current, builds.record_heartbeat
    caller = local()
    def heartbeat(device_id, *args):
        caller.device = device_id
        try:
            return record_heartbeat(device_id, *args)
        finally:
            caller.device = None
    def pause():                # after the first owner check, before the heartbeat is written
        found = original()
        if getattr(caller, "device", None) == aid and not admitted.is_set():
            assert found["stamp"] == first and builds.owner() == aid
            admitted.set()
            assert release.wait(30)
        return found
    monkeypatch.setattr(builds, "record_heartbeat", heartbeat)
    monkeypatch.setattr(builds, "current", pause)
    def snapshot(peer, phase):
        response = peer.get("/api/profiles/status", headers=auth(b))
        assert response.status_code == 200
        view = response.json()
        own = builds.owner()
        pc, installed = view["pc"], view["installed"]
        hb = builds._state_obj(path)
        record = builds._installed()
        def label(key):
            return "A" if key == aid else "B" if key == bid else "other"
        print(phase, "configured", label(own), "visible", label(pc["device_id"]),
              "heartbeat",label(hb["device_id"]),hb["outcome"],hb["stamp"],
              "receipt",label(record["device_id"]),record["stamp"],installed["stamp"],
              "waiting", "waiting" in pc,"failure","failure" in pc,flush=True)
        return own, pc, installed, record, hb
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(c.post,"/api/sync/heartbeat",headers=auth(a),json={"outcome":"error_crash"})
        try:
            assert admitted.wait(10)
            assert cli.main(["unpair","-y",aid],sm_factory=lambda:sm) == 0
            b = token()
            bid = device_of(b)
            assert bid and bid != aid and builds.owner() is None
            peer = TestClient(create_app(sm=sm))
            assert put_zip(peer,b,"live",zip_of({"base/b.json":"{}"})).status_code == 200
            assert builds._installed() is None
            result = builds.run_build(sm,now=TG.NOW+60)
            assert result["ok"] and result["stamp"] != first
            receipt(b,result["stamp"])
            assert peer.post("/api/sync/heartbeat",headers=auth(b),json=WAIT).status_code == 200
            before = snapshot(peer,"before-release")
            assert before[0] == before[1]["device_id"] == before[3]["device_id"] == before[4]["device_id"] == bid
            assert before[2]["stamp"] == before[3]["stamp"] == result["stamp"]
            assert "waiting" in before[1] and "failure" not in before[1]
        finally:
            release.set()
        late = held.result(timeout=10)
        print("admitted-A-response",late.status_code,flush=True)
    after = snapshot(peer,"after-release")
    fresh = snapshot(TestClient(create_app(sm=sm)),"fresh-app")
    assert after == fresh
    assert after[0] == after[1]["device_id"] == bid and "failure" not in after[1]
    assert before[2:4] == after[2:4]
    assert before[4] == after[4], "B's acknowledged heartbeat was replaced"
    assert before[1] == after[1]
    assert late.status_code == 409 and late.json()["error"] == "other_pc"
