import json
from pathlib import Path
import subprocess
import sys
import pytest
from fakes.hub_settings import NATIVE
from test_print_management_admission_anchor import host
from test_print_management_feature import _cfg
from spoolwarden import config
from spoolwarden.plugins.print_management import admission_anchor as anchor

SCRIPT = """
import sys,json,os,io,contextlib
from pathlib import Path
sys.path.insert(0,sys.argv[1]+"/tests/datastore_harness")      # -I ignores PYTHONPATH: the database mode record of this test
import spoolwarden_record_hook
spoolwarden_record_hook.install()
sys.path[0]=sys.argv[1]
from spoolwarden import cli,config,modules
from spoolwarden.cli import context
from spoolwarden.enterprise import store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import admin_ops
from spoolwarden.plugins.print_management import service,admission_anchor as anchor
from spoolwarden.helper import ops_system
assert os.geteuid()!=0 and config.paths().etc==Path(sys.argv[2])
assert admin_ops._owner_connect_kwargs()["dbname"]==sys.argv[3]
assert admin_ops._owner_connect_kwargs()["host"]==sys.argv[4]
context._require_root=lambda: True
helper_client.root_process=lambda: True
anchor._trusted_owner=os.geteuid
out={"pid":os.getpid(),"stage":sys.argv[5],"starts":[],"changes":[]}
ops_system._jobs._not_applying=lambda: None
ops_system._jobs._start_apply=lambda **kw: out["starts"].append(kw)
ops_system._emit_settings_changed=lambda **kw: out["changes"].append(kw["feature"])
config._audit_module_off=lambda cfg: None
def observe():
    names=("server","enterprise","print_management")
    views=[config.load_raw(),config.load(),json.loads(config._file().read_bytes())]
    return dict(flags=[[n in modules.enabled(v) for n in names] for v in views],
                draining=[v["print_management"]["draining"] for v in views],
                activation=service.saved_policy(config.print_management_activation())["print_management"]["draining"]
                if config.print_management_activation() else None)
out["before"]=observe()
if out["stage"]=="drain":
    original=admin_ops.open_owner_connection
    def record(*a,**kw):
        try:
            conn=original(*a,**kw)
        except store.StoreError as exc:
            out["owner"]=type(exc).__name__
            raise
        out["owner"]="connected"
        return conn
    admin_ops.open_owner_connection=record
    stream=io.StringIO()
    with contextlib.redirect_stdout(stream):
        out["rc"]=cli.main(["print-management","drain"])
    out["reported_draining"]="Print management is draining." in stream.getvalue()
    out["unconfirmed"]="unconfirmed" in stream.getvalue()
    out["conditions"]="recovery hold" in stream.getvalue() and "open work" in stream.getvalue()
elif out["stage"].startswith("disable"):
    try:
        out["changed"]=ops_system._module({"name":"print_management","on":False})["changed"]
    except ops_system.Refused as exc:
        out["refusal"]=[exc.status,exc.message]
out["after"]=observe()
store.reset_for_tests()
print("OBS",json.dumps(out))
"""  # child process that runs one drain or disable stage and prints what it saw

@pytest.mark.parametrize("mode",["outage","recovery-hold"])
def test_drain_outage(host,pg_cluster,pg_db,pg_role_conn,monkeypatch,tmp_path,tmp_path_factory,mode):
    assert pg_cluster.data_dir.is_relative_to(tmp_path_factory.getbasetemp())
    assert not pg_cluster.host and pg_cluster.is_running() and pg_db.startswith("t_")
    monkeypatch.setenv("FK_NO_SYSTEMD","1")
    monkeypatch.setenv("FK_BACKUPS",str(tmp_path/"backups"))
    config.save(dict(_cfg(),**NATIVE))
    with pg_role_conn("sw_owner",autocommit=True) as owner:
        with owner.transaction(),owner.cursor() as cur:
            anchor.prepare(cur)
            anchor.open_intake(cur)
        if mode=="recovery-hold":
            with owner.transaction(),owner.cursor() as cur:
                anchor.prepare(cur,recover=True)
    def database(phase):
        with pg_role_conn("sw_owner",autocommit=True) as owner:
            state=owner.execute("SELECT admission_open,recovery_hold FROM production.control WHERE singleton").fetchone()
        with pg_role_conn("sw_helper_r",autocommit=True) as helper:
            clear=helper.execute("SELECT ctx.production_drain_clear()").fetchone()[0]
        print(phase,pg_db,"open/hold",state,"clear",clear,flush=True)
        return state,clear
    def child(stage):
        p=subprocess.run([sys.executable,"-B","-I","-c",SCRIPT,str(Path(__file__).resolve().parents[1]),str(host.parent),pg_db,str(pg_cluster.socket_dir),stage],
                         capture_output=True,text=True,timeout=40)
        if p.returncode:
            print("child exit",p.returncode,stage,p.stderr.splitlines()[-3:],flush=True)
        assert p.returncode==0
        line,=[s for s in p.stdout.splitlines() if s.startswith("OBS ")]
        print(line,flush=True)
        return json.loads(line[4:])
    def pid():
        return int((pg_cluster.data_dir/"postmaster.pid").read_text().splitlines()[0])
    before=database("before")
    original=pid()
    attempts=[]
    if mode=="outage":
        try:
            pg_cluster.stop(mode="fast")
            assert not pg_cluster.is_running()
            print("stopped",original,flush=True)
            drained=child("drain")
            attempts.append(child("disable-offline"))
            assert not pg_cluster.is_running()
        finally:
            if not pg_cluster.is_running():
                pg_cluster.start()
        assert pg_cluster.is_running() and pid()!=original
        print("reconnected",pid(),flush=True)
    else:
        drained=child("drain")
    after=database("after drain online")
    attempts.append(child("disable-online"))
    final=database("after disable")
    reopened=child("reopen")
    def expected(draining):
        return dict(flags=[[True]*3]*3,draining=[draining]*3,activation=draining)
    assert drained["before"]==expected(False)
    assert drained["after"]==expected(True) and drained["rc"]==0 and drained["reported_draining"]
    assert drained["unconfirmed"]==(mode=="outage"), "the drain must say closure is unconfirmed exactly when the database was away"
    assert drained["conditions"]==(mode=="outage"), "the unconfirmed text must name the other conditions that keep disabling refused"
    assert drained["owner"]==("StoreUnavailable" if mode=="outage" else "connected")
    assert before==after==final==((mode=="outage",mode!="outage"),False)
    for item in [drained,*attempts,reopened]:
        assert item["after"]==expected(True)
        assert item["starts"]==item["changes"]==[]
    for attempt in attempts:
        assert attempt["before"]==expected(True)
        assert attempt["refusal"][0]==409
        assert ("cannot verify" if attempt["stage"]=="disable-offline" else "unresolved") in attempt["refusal"][1]
