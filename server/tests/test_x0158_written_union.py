"""RTA-X0158: the names written of one build add up over its reports, also after an older PC sync's report without
names, and each ends the update it names."""
import io,zipfile
import pytest
from starlette.testclient import TestClient
from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.profiles import builds,statexml
from test_x0158_pc_failure_views import state_dirs  # noqa: F401  (the state folders, for every test here)
from test_api_profiles import c,sm,token,auth,device_of,put_zip,zip_of,system_zip
import test_builds_orca as mixed
import test_generate as tg

import test_builds as tb
from spoolwarden.profiles import updates
import json,subprocess,sys
@pytest.mark.parametrize("shape",["union","legacy"])
def test_written_union(c, sm, shape):
    config.save({"slicer_printers":[mixed.SV08],"presets_orca":True})
    tok=token()
    who=device_of(tok)
    headers=auth(tok)
    assert put_zip(c,tok,"system",system_zip()).status_code==200
    assert put_zip(c,tok,"system",mixed.orca_system_zip(),"?target=orca").status_code==200
    assert put_zip(c,tok,"live",zip_of({"keep.json":"{}"}),"?target=orca&user_id=123").status_code==200
    def make(seconds):
        result=builds.run_build(sm,now=tg.NOW+seconds)
        assert result["ok"] and not result.get("waiting")
        stamp=result["stamp"]
        download=c.get("/api/sync/build?stamp="+stamp,headers=headers)
        assert download.status_code==200
        with zipfile.ZipFile(io.BytesIO(download.content)) as z:
            trees={tree:sorted(n.split("/",1)[1][:-5] for n in z.namelist() if n.startswith(tree+"/") and n.endswith(".json")) for tree in ("base","orca")}
        assert all(trees.values())
        print("BUILD",stamp,{k:len(v) for k,v in trees.items()},flush=True)
        return stamp,trees
    def post(stamp,tree_names=None):
        body={"stamp":stamp}
        if tree_names is not None:
            body.update(trees=list(tree_names),written=tree_names)
        result=c.post("/api/sync/installed",headers=headers,json=body)
        assert result.status_code==200
        print("POST",shape,body,"REPLY",result.json(),flush=True)
        return result.json()["installed"]
    def inspect(phase,receipt):
        disk=statexml.read(config.paths().state/"profiles"/"installed.json")
        assert disk["device_id"]==who
        acc=updates.accepted(config.paths().state/"profiles")
        peer=TestClient(create_app(sm=sm))
        def get(path):
            result=peer.get("/api/"+path,headers=headers)
            assert result.status_code==200
            return result.json()
        state=get("sync/state")
        published=get("profiles/status")
        pending=get("profiles/updates")
        assert receipt==state["installed"]==published["installed"]
        assert state["owner"]==who
        accepted=state["accepted_updates"]
        print("READ",phase,{k:v for k,v in disk.items() if k!="device_id"},"approvals",acc,"pending",pending["count"],pending["accepted"],"projection",state["installed"],flush=True)
        assert all(set(accepted[k])==set(acc[k]) for k in ("base","orca"))
        assert pending["accepted"]==sum(map(len,acc.values()))
        fresh="""
from spoolwarden import config,profiles_api
from spoolwarden.profiles import statexml,updates,builds
import sys,json
expected=json.load(sys.stdin)
folder=config.paths().state/"profiles"
assert statexml.read(folder/"installed.json")==expected["disk"]
assert updates.accepted(folder)==expected["acc"]
assert profiles_api._status_view()["installed"]==expected["receipt"]
assert profiles_api._state_view(builds.owner())["accepted_updates"]==expected["accepted"]
print("FRESH",expected["phase"],"matched",flush=True)
"""
        subprocess.run([sys.executable,"-c",fresh],input=json.dumps(dict(disk=disk,acc=acc,receipt=receipt,accepted=accepted,phase=phase)),text=True,check=True,timeout=30)
        return disk,acc,pending
    old,names=make(0)
    seed=post(old,names)
    initial=statexml.read(config.paths().state/"profiles"/"installed.json")
    assert initial["stamp"]==initial["orca_stamp"]==old and initial["written"]==names["base"] and initial["orca_written"]==names["orca"]
    assert put_zip(c,tok,"live",tb._live_zip_of(old),"?user_id=1").status_code==200
    assert put_zip(c,tok,"live",mixed._orca_live_zip_of(old),"?target=orca&user_id=123").status_code==200
    sm.filaments=[dict(f,density=1.31) for f in tb.SUNLU]
    builds.request_rebuild("density")
    stamp,trees=make(60)
    assert stamp!=old
    pending=c.get("/api/profiles/updates",headers=headers).json()
    targets={"base":"bambu_studio","orca":"orca"}
    groups={k:sorted(u["name"] for u in pending["updates"] if u["target"]==target) for k,target in targets.items()}
    assert groups==trees and all(len(g)>=4 for g in groups.values())
    approved=[name for v in groups.values() for name in v[:3]]
    assert len(set(approved))==6
    accept=c.post("/api/profiles/updates/accept",headers=headers,json={"stamp":stamp,"names":approved})
    assert accept.status_code==200 and sorted(row["name"] for row in accept.json()["accepted"])==sorted(approved)
    taken=updates.accepted(config.paths().state/"profiles")
    assert all(sorted(taken[t])==groups[t][:3] for t in groups)
    def check(step,body):
        receipt=post(stamp,body)
        disk,acc,view=inspect(f"{shape}-{step}",receipt)
        assert disk["stamp"]==stamp
        assert disk["orca_stamp"]==(stamp if step else old)
        assert view["count"]==len(view["updates"])
        for k,target in targets.items():
            expected=groups[k][:step]
            field="written" if k=="base" else "orca_written"
            legacy=k=="base" and shape=="legacy"
            done=groups[k] if legacy else expected
            if legacy:
                assert field not in disk
            else:
                assert disk[field]==(expected if step else names[k])
            remaining=groups[k][step:]
            rows=[r for r in view["updates"] if r["target"]==target]
            assert sorted(r["name"] for r in rows)==remaining
            assert acc[k]=={n:taken[k][n] for n in groups[k][step:3]}
            assert sorted(r["name"] for r in rows if r["accepted"])==sorted(acc[k])
            lineage=builds.preset_lineage(target)
            assert lineage["build_id"]==stamp
            installed=sorted(row["name"] for row in lineage["presets"] if row["state"]=="installed")
            print("COVERAGE",shape,step,k,installed,"PENDING",remaining,flush=True)
            assert installed==done
        return disk
    if shape=="legacy":
        check(0,None)
    first=check(1,{k:v[:1] for k,v in groups.items()})
    second=check(2,{k:v[1:2] for k,v in groups.items()})
    assert second["at"]==second["orca_at"]>first["at"]==first["orca_at"]
