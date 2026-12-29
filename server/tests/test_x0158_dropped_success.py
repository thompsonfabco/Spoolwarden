"""RTA-X0158: the Hub took an install report but its answer was lost. The retry is the same installation: it moves no
time and hides no later failure. Every step runs in its own process."""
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

class Hub(client.Client):
    def __init__(self): self.calls=[]
    def state(self):
        self.calls.append("state")
        return profiles_api._state_view("a")
    def upload(self,kind,data,**kw):
        self.calls.append("upload-"+kind)
        return {kind+"_hash":b.store_upload(kind,io.BytesIO(data),device_id="a",**kw)}
    def rebuild(self,live_hash,orca_live_hash=None):
        self.calls.append("rebuild")
        b.request_rebuild("sync",live_hash,orca_live_hash=orca_live_hash)
    def heartbeat(self,outcome,waiting_since=None,app=None):
        self.calls.append("heartbeat-"+outcome)
        return b.record_heartbeat("a",outcome,waiting_since,app)
    def build(self,stamp):
        self.calls.append("build-"+stamp)
        return b.build_zip(stamp,"xml")
    def _request(self,method,path,data,content_type):
        assert (method,path)==("POST","/api/sync/installed")
        body=json.loads(data)
        self.calls.append(body)
        result=b.record_installed(device_id="a",**body)
        stored=b._installed()
        assert stored["stamp"]==stored["orca_stamp"]==result["stamp"]==STAMP
        assert stored["device_id"]=="a" and stored["written"]==[base] and stored["orca_written"]==[new]
        assert stored["at"]==stored["orca_at"]==result["at"]
        print("ACCEPTED",stored,flush=True)
        capture(self.phase)
        if self.phase=="delivery":
            raise client.Offline("lost success reply")
        return {"installed":profiles_api._iso_at(result)}

def offer():
    folder=b._builds()/STAMP
    rows=[]
    for tree,name,preset in [("base",base,dict(PRESET,name=base,nozzle_temperature=["220"])),("orca",new,dict(OPRESET,name=new,nozzle_temperature=["225"]))]:
        (folder/tree).mkdir(parents=True)
        (folder/tree/(name+".json")).write_text(json.dumps(preset))
        (folder/tree/(name+".info")).write_text("sync_info = \nsetting_id = \n")
        rows.append(dict(target="orca" if tree=="orca" else b.generate.BAMBU_STUDIO,name=name))
    meta=b.meta()
    common=dict(stamp=STAMP,live_hash=meta["live_hash"],orca_live_hash=meta["orca_live_hash"],created=T0+60)
    b._write_json(folder/"BUILD.json",dict(common,presets=rows,stale=[],problems=[]))
    b._write_json(b._dir()/"current.json",dict(common,presets=1,orca_presets=1,problems=0))

def child(root,mode):
    app=root/"appdata"
    if mode=="seed":
        config.save({"placement":{"box_count":2},"presets_orca":True})
        tb.pair("a")
        f=studio_fixture.make(app,base={PRESET["name"]:(PRESET,INFO)})
        o=orca_fixture.make(app,presets={N:(OPRESET,OINFO)},install=root/"pf",opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    else:
        br=app/"BambuStudioBeta"
        oroot=app/"OrcaSlicer"
        f=studio.StudioFolders(br,br.name,"1234567890",br/"user"/"1234567890"/"filament",br/"system"/"BBL"/"filament")
        o=studio.OrcaFolders(oroot,orca_fixture.USER_ID,oroot/"user"/orca_fixture.USER_ID/"filament",oroot/"system"/"BBL"/"filament",root/"pf",root/"pf/resources/profiles/OrcaFilamentLibrary.opc")
    dirs=store.data_dirs(root/"local")
    import hashlib
    h=Hub()
    h.phase="delivery" if mode=="seed" else mode
    writes=[]
    def install(*args,**kwargs):
        result=installer.install(*args,**kwargs)
        writes.append([result.installed,result.installed_orca])
        return result
    def run(seconds):
        return sync.run_once(h,f,dirs,now=T0+seconds,running=lambda:False,orca=o,orca_running=lambda:False,install=install)
    if mode=="seed":
        assert run(0)=="uploaded"
        h.calls.clear()
        offer()
        try:
            run(60)
        except client.Offline as exc:
            assert str(exc)=="lost success reply"
            result="lost accepted reply"
        else:
            raise AssertionError("expected dropped reply")
    elif mode=="warning":
        h.heartbeat("error_crash")
        result="warning accepted"
        capture("warning")
    elif mode=="retry":
        result=run(120)
        capture("settled")
    else:
        result="read only"
        capture("fresh")
    local=sync_io.load_state(dirs)
    def identity(path):
        return [path.name,path.stat().st_ino,path.stat().st_mtime_ns,hashlib.sha256(path.read_bytes()).hexdigest()]
    files=[identity(f.user_filament/"base"/(base+".json")),identity(o.user_filament/(new+".json"))]
    data=dict(result=result,calls=h.calls,writes=writes,hub=b._installed(),pc=local["installed"],pending=local.get("report"),files=files,hb=b._state_obj(b._dir()/b.HEARTBEAT))
    print("READ",mode,os.getpid(),data,flush=True)
    (root/(mode+".json")).write_text(json.dumps(data))

def capture(phase):
    response=profiles_api._status_view()
    print("STATUS_JSON",phase,json.dumps(response,sort_keys=True),flush=True)
    (Path(sys.argv[1])/(phase+"-status.json")).write_text(json.dumps(response))

def test_dropped_success(tmp_path):
    root=tmp_path/"kit"
    env=os.environ.copy()
    for part in ("etc","state","opt"):
        (root/part).mkdir(parents=True,exist_ok=True)
        env["SPOOLWARDEN_"+part.upper()]=str(root/part)
    def launch(mode):
        subprocess.run([sys.executable,__file__,str(root),mode],env=env,check=True,timeout=30)
        return json.loads((root/(mode+".json")).read_text())
    first,warn,retry,fresh=[launch(mode) for mode in ("seed","warning","retry","fresh")]
    def status(key):
        return json.loads((root/(key+"-status.json")).read_text())
    assert first["writes"]==[[[base],[new]]] and first["calls"].count("build-"+STAMP)==1
    assert first["pending"]==warn["pending"]==STAMP and retry["pending"] is fresh["pending"] is None
    for item in (warn,retry,fresh):
        assert not item["writes"] and "build-"+STAMP not in item["calls"]
        assert first["files"]==item["files"] and first["pc"]==item["pc"]
    reports=[[x for x in z["calls"] if isinstance(x,dict)] for z in (first,retry)]
    assert len(reports[0])==1 and reports[0]==reports[1]
    assert first["hub"]==warn["hub"] and retry["hub"]==fresh["hub"]
    assert first["hub"]["at"] < warn["hb"]["at"] and warn["hb"]["outcome"]=="error_crash"
    assert status("warning")["pc"]["failure"]["class"]=="error_crash"
    assert status("settled")==status("fresh")
    for key in ("delivery","warning","retry","settled","fresh"):
        assert status(key)["installed"]["stamp"]==STAMP
    assert retry["hb"]==warn["hb"]==fresh["hb"]
    assert status("retry")["pc"].get("failure")==status("warning")["pc"]["failure"], "duplicate acknowledgement masked newer warning"
    assert first["hub"]==retry["hub"], "duplicate acknowledgement changed installation time"

if __name__=="__main__":
    child(Path(sys.argv[1]),sys.argv[2])
