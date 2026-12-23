"""RTA-X0158: the install report route takes each shape a PC sends for a build with presets for both slicers."""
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

@pytest.mark.parametrize("prior",[False,True],ids=["fresh","existing-base"])
@pytest.mark.parametrize("shape",["legacy","base","mixed","orca"])
def test_mounted_installed(c, sm, prior, shape):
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
    def submit(stamp,trees,kind):
        body={"stamp":stamp}
        if kind!="legacy":
            keys=["base","orca"] if kind=="mixed" else [kind]
            body.update(trees=keys,written={key:trees[key] for key in keys})
        return c.post("/api/sync/installed",headers=headers,json=body)
    path=config.paths().state/"profiles"/"installed.json"
    def durable():
        return statexml.read(path) if statexml.exists(path) else None
    def raw():
        file=statexml.xml_path(path)
        return file.read_bytes() if file.exists() else None
    assert durable() is None
    if prior:
        old,oldtrees=make(0)
    stamp,trees=make(60)
    if prior:
        assert stamp!=old
        seed=submit(old,oldtrees,"base")
        assert seed.status_code==200
        assert durable()["stamp"]==old and durable()["written"]==oldtrees["base"] and "orca_stamp" not in durable()
    previous=durable()
    saved=raw()
    r=submit(stamp,trees,shape)
    answer=r.json()
    stored=durable()
    reopened=TestClient(create_app(sm=sm))
    views=[]
    for endpoint in ("/api/sync/state","/api/profiles/status"):
        view=reopened.get(endpoint,headers=headers)
        assert view.status_code==200
        views.append(view.json()["installed"])
    print("HTTP",shape,prior,r.status_code,answer.get("error"),answer.get("installed"),flush=True)
    print("DISK",shape,prior,"prior",(previous or {}).get("stamp"),"base",(stored or {}).get("stamp"),"orca",(stored or {}).get("orca_stamp"),"unchanged",saved==raw(),"views",views,flush=True)
    assert views[0]==views[1]
    if r.status_code!=200:
        assert r.status_code==400 and answer["error"]=="bad_request"
        assert saved==raw() and previous==stored
        assert (views[0] or {}).get("stamp")== (previous or {}).get("stamp")
    assert r.status_code==200, "client report refused for populated build"
    assert stored["device_id"]==who
    assert answer["installed"]==views[0] and views[0]["stamp"]==stamp
    if shape in ("legacy","base","mixed"):
        assert stored["stamp"]==stamp
        if shape=="legacy":
            assert "written" not in stored
        else:
            assert stored["written"]==trees["base"]
    if shape in ("mixed","orca"):
        assert stored["orca_stamp"]==stamp and stored["orca_written"]==trees["orca"]
    else:
        assert "orca_stamp" not in stored
