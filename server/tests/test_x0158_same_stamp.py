"""RTA-X0158: the current build is installed in Bambu Studio only; a later run with Orca Slicer, alone or with Bambu
Studio, installs the same build there too. Every step runs in its own process."""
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
        return {"installed":b.record_installed(device_id="a",**body)}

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
    def step(t,folders,orca):
        h=Hub()
        writes=[]
        def install(*a,**kw):
            result=installer.install(*a,**kw)
            writes.append([result.installed,result.installed_orca])
            return result
        result=sync.run_once(h,folders,dirs,now=T0+t,running=lambda:False,orca=orca,orca_running=lambda:False,install=install)
        print(mode,os.getpid(),t,result,h.calls,writes,flush=True)
        return result,h.calls
    if mode=="seed":
        assert step(0,f,o)[0]=="uploaded"
        offer()
        assert step(60,f,None)[0]=="installed"
    else:
        st=b.state_view("a")
        local=treehash.tree_hash(o.user_filament)
        print("START",mode,"Orca local, Hub, build",local,st["orca_live_hash"],st["build"]["orca_live_hash"],"Bambu local, Hub, build",treehash.tree_hash(f.user_filament),st["live_hash"],st["build"]["live_hash"],flush=True)
        assert st["orca_target"] and st["owner"]=="a" and not st["accepted_updates"]["base"] and not st["accepted_updates"]["orca"]
        assert st["build"]["stamp"]==st["installed"]["stamp"]==STAMP
        if mode in ("orca","both"):
            assert local==st["orca_live_hash"]==st["build"]["orca_live_hash"]
            assert b._installed()["written"]==[base] and "orca_stamp" not in b._installed()
        step(180 if mode.endswith("fresh") else 120,None if mode.startswith("orca") else f,o)
    local=sync_io.load_state(dirs)
    data=dict(hub=b._installed(),pc=local["installed"],pending=local.get("report"),base=sorted(p.stem for p in (f.user_filament/"base").glob("*.json")),orca=sorted(p.stem for p in o.user_filament.glob("*.json")),snap=sorted(p.stem for p in (dirs.installed/"orca").glob("*.json")),last=local.get("last",{}).get("outcome"))
    print("READ",mode,data,flush=True)
    (root/(mode+".json")).write_text(json.dumps(data))

def test_same_stamp(tmp_path):
    def launch(root,mode):
        env=os.environ.copy()
        for part in ("etc","state","opt"):
            (root/part).mkdir(parents=True,exist_ok=True)
            env["SPOOLWARDEN_"+part.upper()]=str(root/part)
        subprocess.run([sys.executable,__file__,str(root),mode],env=env,check=True,timeout=30)
        return json.loads((root/(mode+".json")).read_text())
    seed=tmp_path/"seed"
    original=launch(seed,"seed")
    assert original["hub"]["written"]==[base] and original["pc"]["trees"]==["base"] and new not in original["orca"]
    data={}
    for mode in ("orca","both"):
        root=tmp_path/mode
        shutil.copytree(seed,root)
        data[mode]=[launch(root,mode),launch(root,mode+"-fresh")]
    for mode in ("both","orca"):
        for entry in data[mode]:
            assert base in entry["base"] and entry["pending"] is None
            assert new in entry["orca"] and new in entry["snap"], mode
            assert entry["hub"]["orca_stamp"]==STAMP and entry["hub"]["orca_written"]==[new]
            assert "orca" in entry["pc"]["trees"]
if __name__=="__main__":
    child(Path(sys.argv[1]),sys.argv[2])
