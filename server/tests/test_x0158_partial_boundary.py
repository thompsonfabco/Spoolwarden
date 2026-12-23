"""RTA-X0158: what the Hub knows of an install stopped part-way, without a later report and after one for both slicers."""
import json,sys,subprocess,hashlib
from pathlib import Path
import pytest
from spoolwarden import config
from spoolwarden.profiles import builds as b,statexml
from test_x0158_pc_failure_views import state_dirs  # noqa: F401  (the state folders, for every test here)
from test_api_profiles import c,sm,token,auth,device_of
import test_generate as tg
import test_builds as tb
import test_builds_orca as mixed
pc=Path(__file__).resolve().parents[2]/"pc-sync"      # the PC client under test
sys.path[:0]=[str(pc),str(pc/"tests")]
import orca_fixture,studio_fixture
from sw_sync import client,sync,sync_io,store,installer

@pytest.mark.parametrize("branch",["no-receipt","mixed"])
def test_partial_boundary(tmp_path,c,sm,monkeypatch,branch):
    edit_tree='orca'
    config.save({"slicer_printers":[mixed.SV08],"presets_orca":True})
    tok=token()
    who=device_of(tok)
    headers=auth(tok)
    calls=[]
    class Hub(client.Client):
        def __init__(self): pass
        def _request(self,method,path,data=None,content_type=None,raw=False,**kw):
            h=dict(headers)
            if content_type:
                h["Content-Type"]=content_type
            res=c.request(method,path,headers=h,content=data)
            entry=(method,path,res.status_code,json.loads(data) if method=="POST" else None)
            calls.append(entry)
            print("HTTP",entry,flush=True)
            assert res.is_success, res.text[:100]
            return res.content if raw else res.json()
    h=Hub()
    sysdir=tmp_path/"sys"
    sysdir.mkdir()
    for name,cfg in tg.presets().items():
        (sysdir/(name+".json")).write_text(json.dumps(cfg))
    f=studio_fixture.make(tmp_path/"pc",system_src=sysdir)
    o=orca_fixture.make(tmp_path/"pc",system={n+".json":v for n,v in mixed.TGO.orca_bbl().items()},install=tmp_path/"opc",opc=orca_fixture.opc_blob(json.loads(mixed.TGO.ORCA_INDEX.read_bytes())["presets"]))
    dirs=store.data_dirs(tmp_path/"local")
    roots={"base":f.user_filament/"base","orca":o.user_filament}
    reports=[]
    def observe(*args,**kwargs):
        result=installer.install(*args,**kwargs)
        record={key:getattr(result,key) for key in ("installed","installed_orca","kept","kept_orca")}
        reports.append(record)
        print("ACTUAL INSTALLER",branch,record,flush=True)
        return result
    def run(n,both=True):
        result=sync.run_once(h,f,dirs,install=observe,now=tg.NOW+n*60,running=lambda:False,orca=o if both else None,orca_running=lambda:False)
        print("RUN",n,result,sync_io.load_state(dirs).get("last"),flush=True)
        return result
    def build(n,density):
        if density:
            sm.filaments=[dict(x,density=density) for x in tb.SUNLU]
            b.request_rebuild("density")
        res=b.run_build(sm,now=tg.NOW+60*n)
        print("BUILD",n,res.get("stamp"),res.get("problems"),res.get("error"),flush=True)
        assert res["ok"] and not res.get("waiting")
        stamp=res["stamp"]
        m=b.manifest(stamp)
        values={}
        for tree in roots:
            values[tree]={}
            for p in sorted((b._builds()/stamp/tree).glob("*.json")):
                doc=json.loads(p.read_bytes())
                values[tree][p.stem]={k:doc.get(k) for k in ("filament_density","nozzle_temperature")}
        summary={k:m.get(k) for k in ("inapp","orca_inapp","deleted","orca_deleted","restored","orca_restored")}
        print("OFFER",stamp,summary,values,flush=True)
        return stamp,summary,values
    def read(phase):
        local=sync_io.load_state(dirs)
        disk=b._installed()
        meta=b.meta()
        record=dict(pc={k:local.get(k) for k in ("installed","report","partial")},partial_dir=dirs.partial.exists(),hub={k:v for k,v in disk.items() if k!="device_id"},metadata={k:meta.get(k) for k in ("partial","orca_partial","live_hash","orca_live_hash")},deleted=statexml.read(b._dir()/"deleted.json"))
        assert disk["device_id"]==who
        print("READ",phase,record,flush=True)
        code="""
import sys,json
sys.path.insert(0,sys.argv[1])
from sw_sync import store,sync_io
from spoolwarden.profiles import builds as b,statexml
d=store.data_dirs(sys.argv[2])
r=json.load(sys.stdin)
s=sync_io.load_state(d)
assert all(s.get(k)==v for k,v in r['pc'].items())
assert d.partial.exists()==r['partial_dir']
assert {k:v for k,v in b._installed().items() if k!='device_id'}==r['hub']
assert all(b.meta().get(k)==v for k,v in r['metadata'].items())
assert statexml.read(b._dir()/'deleted.json')==r['deleted']
print('FRESH',sys.argv[3],'matched',flush=True)
"""
        subprocess.run([sys.executable,"-c",code,str(pc),str(tmp_path/"local"),phase],input=json.dumps(record),text=True,check=True,timeout=30)
        return record
    assert run(0)=="uploaded"
    old,_,first=build(1,None)
    assert len(first["base"])==4 and len(first["orca"])==6
    assert run(2)=="installed"
    assert b._installed()["orca_stamp"]==old
    stamp,_,second=build(3,1.31)
    pending=c.get("/api/profiles/updates",headers=headers).json()
    names=[row["name"] for row in pending["updates"]]
    print("PENDING",names,flush=True)
    assert len(names)==10
    accept=c.post("/api/profiles/updates/accept",headers=headers,json={"stamp":stamp,"names":names})
    assert accept.status_code==200 and len(accept.json()["accepted"])==10
    completed={"base":[],"orca":[]}
    original=installer.write_preset
    def interrupt(live,fname,src_json,*args,**kw):
        tree=src_json.parent.name
        if tree=="orca" and len(completed[tree])==3:
            raise OSError("simulated fourth Orca write interruption")
        original(live,fname,src_json,*args,**kw)
        completed[tree].append(src_json.stem)
    with monkeypatch.context() as mp:
        mp.setattr(installer,"write_preset",interrupt)
        with pytest.raises(OSError,match="simulated fourth"):
            run(4)
    marker=sync_io.read_valid_marker_or_clear(dirs)
    print("INTERRUPTED",completed,marker,flush=True)
    assert marker["stamp"]==stamp and marker["orca"] and len(completed["base"])==4 and len(completed["orca"])==3
    edit=completed[edit_tree][0]
    target=roots[edit_tree]/(edit+".json")
    doc=json.loads(target.read_bytes())
    def live_fields(phase):
        for name in completed["orca"]:
            raw=(roots["orca"]/(name+".json")).read_bytes()
            values=json.loads(raw)
            print("LIVE",phase,name,{k:values[k] for k in ("filament_density","nozzle_temperature") if k in values},hashlib.sha256(raw).hexdigest(),flush=True)
    live_fields("before-edit")
    if edit_tree=="orca":
        doc["nozzle_temperature"]=["233"]
    else:
        doc["nozzle_temperature"]=["233"]*len(doc["nozzle_temperature"])
    target.write_text(json.dumps(doc))
    gone=sorted(set(second["orca"])-set(completed["orca"]))[-1]
    for suffix in (".json",".info"):
        (roots["orca"]/(gone+suffix)).unlink()
    def orca_bytes():
        return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in roots["orca"].glob("*.json")}
    live_fields('after-edit')
    unchanged=orca_bytes()
    print("EDIT",edit_tree,edit,doc["nozzle_temperature"],"DELETED",gone,"ORCA",unchanged,flush=True)
    run(5)
    partial=read("partial")
    live_fields('partial')
    assert partial["pc"]["partial"]["stamp"]==partial["metadata"]["partial"]==partial["metadata"]["orca_partial"]==stamp
    assert partial["hub"]["stamp"]==partial["hub"]["orca_stamp"]==old
    carry,mid,third=build(6,1.33)
    calls.clear()
    reports.clear()
    def inventory():
        return {k:{p.stem:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.glob("*.json")} for k,root in roots.items()}
    inventory_before=inventory()
    if branch=="mixed":
        outcome=run(7)
    middle=read(branch)
    live_fields(branch)
    print("BOUNDARY",branch,calls,reports,"LIVE CHANGES",{tree:[n for n,hsh in files.items() if inventory_before[tree].get(n)!=hsh] for tree,files in inventory().items()},flush=True)
    if branch=="mixed":
        assert outcome=="installed" and middle["hub"]["stamp"]==middle["hub"]["orca_stamp"]==carry
    else:
        assert not calls and not reports and middle["hub"]==partial["hub"]
    last,end,fourth=build(8,1.35)
    final=read("final")
    live_fields("final")
    offered=c.get("/api/profiles/updates",headers=headers).json()
    print("PENDING FINAL",[(x["target"],x["name"],x["keys"]) for x in offered["updates"]],flush=True)
    assert final["hub"]==middle["hub"] and final["pc"]==middle["pc"]
    assert not final["pc"]["report"]
    assert final["pc"]["installed"]["trees"]==["base","orca"]
    if branch=="mixed":
        assert not final["partial_dir"] and final["pc"]["partial"] is None
        assert final["metadata"]["partial"] is final["metadata"]["orca_partial"] is None
        assert len(reports)==1
        rec=reports[0]
        for tree,key in (("base",""),("orca","_orca")):
            written=rec["installed"+key]
            kept=rec["kept"+key]
            assert sorted(written)==sorted(final["hub"]["written" if tree=="base" else "orca_written"])
            assert sorted(written+kept)==sorted(third[tree])
            assert all(inventory()[tree][n]==inventory_before[tree][n] for n in kept)
    else:
        assert final["partial_dir"] and final["pc"]["partial"]["stamp"]==stamp
        assert final["metadata"]["partial"]==final["metadata"]["orca_partial"]==stamp
    assert unchanged==orca_bytes() and inventory_before==inventory()
    issues=[]
    for phase,summary,sets,wanted in (("partial",mid,third,"1.33"),(branch,end,fourth,"1.35")):
        if gone in sets["orca"] or gone not in summary["orca_deleted"]:
            issues.append((phase,"deleted",gone))
        if sets[edit_tree].get(edit,{}).get("nozzle_temperature")!=doc["nozzle_temperature"]:
            issues.append((phase,"edit",edit))
        for name in completed["orca"]:
            observed=sets["orca"].get(name,{}).get("filament_density")
            if observed!=[wanted]:
                issues.append((phase,name,"density",observed,wanted))
    print("DIFFERENCES",issues,flush=True)
    assert not issues
    assert set(completed["orca"]).issubset({x["name"] for x in offered["updates"] if x["target"]=="orca" and "filament_density" in x["keys"]})
