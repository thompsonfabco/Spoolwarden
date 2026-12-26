"""RTA-X0158: an older Hub refused the report of an Orca Slicer only install. The run goes on, the report is sent
again, and a newer build and the owner's edits are not held up. Every step runs in its own process."""
import io,json,sys,os,shutil,subprocess
from pathlib import Path
server=Path(__file__).resolve().parents[1]      # the Hub's source folder
pc=server.parent/"pc-sync"      # the PC client under test
sys.path[:0]=[str(pc),str(pc/"tests"),str(server),str(server/"tests")]
from spoolwarden import config,profiles_api
from spoolwarden.profiles import builds as b
import test_builds as tb
import orca_fixture,studio_fixture
from test_sync import PRESET,INFO,STAMP,T0
from test_orca_sync import N,OPRESET,OINFO
from sw_sync import client,sync,sync_io,store,studio,treehash,installer
base="Acme Green PLA @BBL H2D"      # the build's Bambu Studio preset
new="Acme Green PLA @SV08 MAX 0.4"      # the build's new Orca Slicer preset

from spoolwarden.profiles.errors import ProfileError
import pytest,hashlib
pending_stamp="20261102-010205"      # the build whose report the older Hub refused
next_stamp="20261102-010207"      # the build made after it
last_stamp="20261102-010209"      # the build made after the edit was sent
later="Acme Blue PLA @SV08 MAX 0.4"      # the Orca Slicer preset only the next build has

class Hub(client.Client):
    def __init__(self,older): self.calls,self.older=[],older
    def state(self):
        state=profiles_api._state_view("a")
        if self.older:
            state.pop("installed_trees",None)      # 0.8.2 keeps no install record per slicer
        self.calls.append(["state",(state.get("build") or {}).get("stamp")])
        return state
    def upload(self,kind,data,**kw):
        self.calls.append(["upload",kind])
        return {kind+"_hash":b.store_upload(kind,io.BytesIO(data),device_id="a",**kw)}
    def rebuild(self,live_hash,orca_live_hash=None):
        self.calls.append(["rebuild"])
        b.request_rebuild("sync",live_hash,orca_live_hash=orca_live_hash)
    def heartbeat(self,outcome,waiting_since=None,app=None):
        self.calls.append(["heartbeat",outcome])
        return b.record_heartbeat("a",outcome,waiting_since,app)
    def build(self,stamp):
        self.calls.append(["download",stamp])
        return b.build_zip(stamp,"xml")
    def _request(self,method,path,data,content_type):
        assert (method,path)==("POST","/api/sync/installed")
        body=json.loads(data)
        self.calls.append(["report",body])
        if self.older and "base" not in body["trees"]:      # the Hub before Orca Slicer only reports
            raise client.ApiError(400,"bad_request","trees must be [\"base\"] or [\"base\", \"orca\"]")
        try:
            result=b.record_installed(device_id="a",**body)
        except ProfileError as exc:
            self.calls.append(["response",exc.status,exc.code,exc.message])
            raise client.ApiError(exc.status,exc.code,exc.message)
        self.calls.append(["accepted",result])
        return {"installed":result}

def offer(stamp,n,temperature="225"):
    folder=b._builds()/stamp
    rows=[]
    values=[("base",base,dict(PRESET,name=base,nozzle_temperature=["220"]))]
    if n>=2:
        values.append(("orca",new,dict(OPRESET,name=new,nozzle_temperature=[temperature])))
    if n==3:
        values.append(("orca",later,dict(OPRESET,name=later,nozzle_temperature=["230"])))
    for tree,name,preset in values:
        (folder/tree).mkdir(parents=True,exist_ok=True)
        (folder/tree/(name+".json")).write_text(json.dumps(preset))
        (folder/tree/(name+".info")).write_text("sync_info = \nsetting_id = \n")
        rows.append(dict(target="orca" if tree=="orca" else b.generate.BAMBU_STUDIO,name=name))
    meta=b.meta()
    common=dict(stamp=stamp,live_hash=meta["live_hash"],orca_live_hash=meta["orca_live_hash"],created=T0+60*n)
    b._write_json(folder/"BUILD.json",dict(common,presets=rows,stale=[],problems=[]))
    b._write_json(b._dir()/"current.json",dict(common,presets=1,orca_presets=n-1,problems=0))
    print("SYNTHETIC OFFER",stamp,rows,flush=True)

def child(root,mode,older):
    app=root/"appdata"
    dirs=store.data_dirs(root/"local")
    if mode=="seed":
        config.save({"placement":{"box_count":2},"presets_orca":True})
        tb.pair("a")
        o=orca_fixture.make(app,presets={N:(OPRESET,OINFO)},install=root/"pf",opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
        dirs.ensure()
        b.store_upload("live",io.BytesIO(tb.zip_of({"base/"+base+".json":json.dumps(dict(PRESET,name=base))})),device_id="a",user_id="123")
    else:
        oroot=app/"OrcaSlicer"
        o=studio.OrcaFolders(oroot,orca_fixture.USER_ID,oroot/"user"/orca_fixture.USER_ID/"filament",oroot/"system"/"BBL"/"filament",root/"pf",root/"pf/resources/profiles/OrcaFilamentLibrary.opc")
    f=studio_fixture.make(app,base={PRESET["name"]:(PRESET,INFO)}) if mode=="both" else None
    def read():
        st=sync_io.load_state(dirs)
        status=profiles_api._status_view()
        return dict(local={k:st.get(k) for k in ("installed","report","held_reports","heartbeat","orca_live_owed")},hub=b._installed(),visible=status["installed"],warning=status["pc"].get("failure"),files={str(p.relative_to(app)):hashlib.sha256(p.read_bytes()).hexdigest() for p in app.rglob("*.json")},snapshot={str(p.relative_to(dirs.installed)):hashlib.sha256(p.read_bytes()).hexdigest() for p in dirs.installed.rglob("*.json")})
    def run(n):
        hub=Hub(older)
        def install(*args,**kwargs):
            hub.calls.append(["installer"])
            return installer.install(*args,**kwargs)
        try:
            out=sync.run_once(hub,f,dirs,now=T0+n*60,running=lambda:False,orca=o,orca_running=lambda:False,install=install)
        except client.ApiError as exc:
            out="api-"+str(exc.status)
        print("SIMULATED TRANSPORT",mode,os.getpid(),out,hub.calls,flush=True)
        return out,hub.calls
    target=o.user_filament/(new+".json")
    if mode=="seed":
        assert run(0)[0]=="uploaded"
        offer(STAMP,1)
        assert run(1)[0]=="refused"
        offer(pending_stamp,2)
        outcome,calls=run(2)
        seed=read()
        print("PENDING",seed,flush=True)
        assert outcome=="installed", "a refused report stopped the run"
        assert seed["local"]["report"] is None and len(seed["local"]["held_reports"])==1
        assert seed["local"]["held_reports"][0]["stamp"]==pending_stamp and seed["local"]["held_reports"][0]["trees"]==["orca"]
        assert ["upload","orca_live"] in calls
        assert seed["warning"]["class"]=="error_server" and seed["hub"] is None
        preset=json.loads(target.read_bytes())
        assert preset["nozzle_temperature"]==["225"]
        preset["nozzle_temperature"]=["228"]
        target.write_text(json.dumps(preset))
        offer(next_stamp,3)
        return
    before=read()
    assert before["local"]["held_reports"][0]["stamp"]==pending_stamp and json.loads(target.read_bytes())["nozzle_temperature"]==["228"]
    out,calls=run(3)
    after=read()
    print("BEFORE",mode,before,"AFTER",after,flush=True)
    offer(last_stamp,3,"225" if older else "228")       # the older Hub cannot know the owner's edit
    final,_=run(4)
    (root/"result.json").write_text(json.dumps(dict(before=before,after=after,calls=calls,out=out,final=final,end=read(),
        edited=json.loads(target.read_bytes())["nozzle_temperature"],newer=(o.user_filament/(later+".json")).exists())))

def launch(root,mode,hub):
    env=os.environ.copy()
    for part in ("etc","state","opt"):
        (root/part).mkdir(parents=True,exist_ok=True)
        env["SPOOLWARDEN_"+part.upper()]=str(root/part)
    subprocess.run([sys.executable,__file__,str(root),mode,hub],env=env,check=True,timeout=30)

@pytest.fixture
def seeded(tmp_path):
    root=tmp_path/"seed"
    launch(root,"seed","older")
    return root

@pytest.mark.parametrize("hub",["updated","older"])
@pytest.mark.parametrize("mode",["orca","both"])
def test_next_build(tmp_path,seeded,mode,hub):
    root=tmp_path/mode
    shutil.copytree(seeded,root)
    launch(root,mode,hub)
    result=json.loads((root/"result.json").read_text())
    calls=result["calls"]
    assert calls[0]==["state",next_stamp]
    assert calls[1][0]=="report"
    held=result["before"]["local"]["held_reports"][0]
    assert calls[1][1]==dict(stamp=pending_stamp,trees=["orca"],written={"orca":[new]},install_id=held["install_id"])
    assert result["before"]["files"]==result["after"]["files"]
    assert result["before"]["snapshot"]==result["after"]["snapshot"]
    assert result["out"]!="api-400", "pending report rejected before successor reconciliation"
    assert ["upload","orca_live"] in calls and ["rebuild"] in calls       # the owner's edit reached the Hub
    after=result["after"]
    if hub=="updated":
        assert not after["local"]["held_reports"] and after["hub"]["orca_stamp"]==pending_stamp
        assert after["visible"]["stamp"]==pending_stamp and after["warning"] is None
    else:
        assert [dict(row,tried=None) for row in after["local"]["held_reports"]]==[dict(held,tried=None)] and after["hub"] is None
        assert after["warning"]["class"]=="error_server"
    # the next build goes in, and the edit is still there
    assert result["final"]=="installed" and result["newer"] and result["edited"]==["228"]
    assert result["end"]["local"]["installed"]["stamp"]==last_stamp

if __name__=="__main__":
    child(Path(sys.argv[1]),sys.argv[2],sys.argv[3]=="older")
