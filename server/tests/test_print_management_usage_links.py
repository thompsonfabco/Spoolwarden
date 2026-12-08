"""Managed accounting records source evidence without becoming an inventory writer."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden import config, inventory_backends, inventory_identity
from spoolwarden.bridge import usage
from spoolwarden.bridge.klipper import usage as klipper_usage
from spoolwarden.enterprise.store.repos import production_jobs, production_usage
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.plugins.print_management import external_runs, usage_cutover, usage_links
from test_enterprise_pg_job_lifecycle import _paused_run, _session
from test_inventory_backends import NATIVE, OLD
from test_print_management_uploads import uploads


@pytest.mark.parametrize("family,backend", [("bambu","native"),("klipper","native")])
def test_repeat_authoritative_source_and_cutover(pg_store, pg_role_conn, tmp_path, monkeypatch, family, backend):
    from contextlib import closing
    import sqlite3

    from spoolwarden.inventory_database import NativeInventory, import_inventory
    from spoolwarden.inventory_client import InventoryClient

    monkeypatch.setenv("FK_STATE", str(tmp_path/"state"))
    cfg = {"inventory_backend":backend,"spoolman_url":inventory_backends.NATIVE_URL if backend=="native" else "http://writer.invalid"}
    selected = inventory_identity.authority_id(cfg)
    owner = pg_role_conn("sw_owner",autocommit=True)
    user, token = _session(owner,"usage-source-owner","administrator")
    other, outsider = _session(owner,"usage-source-foreign","operator")
    with owner.transaction(),owner.cursor() as cur:
        assert usage_cutover.activate(cur,0,backend,selected,"a"*64,"d"*64 if backend=="native" else None,
                                      "fixture custody" if backend=="native" else None)==1
    plate, attempt, pid, _, _, operation = _paused_run(owner,pg_store,user,cost_authority=selected)
    epoch,enrollment = owner.execute("SELECT c.event_epoch,t.generation FROM production.control c CROSS JOIN "
        "production.endpoint_target_revision t WHERE t.kind='physical' AND t.target_id=%s",(pid,)).fetchone()
    with owner.transaction(),owner.cursor() as cur:
        cur.execute("INSERT INTO production.spool_guard VALUES(%s,'7','birth')",(selected,))
        cur.execute("INSERT INTO production.material_reservation(attempt_id,owner_id,project_key,channel,authority_id,spool_id,"
                    "registration_marker,authority_generation,mapping_revision,source_revision,remaining_lower_g,reserved_g,"
                    "expires_at,state) VALUES(%s,%s,'',0,%s,'7','birth',1,1,'source-v1',100,15,now()+interval '1 hour','held')",
                    (attempt,user,selected))
    if family=="bambu":
        # Its immutable log records whole seconds. Start the observation after the enrollment second.
        import time
        time.sleep(1.01)
    seen = datetime.now(timezone.utc)
    with pg_store["service"].write.task("production_run_observe") as tx:
        observed = production_jobs.observe_attempt(tx,epoch=epoch,enrollment=enrollment,observation_id=uuid4(),attempt_id=attempt,
            printer_id=pid,generation=1,run="run-42",state="completed",artifact_digest="1"*64,plate_id=plate,
            operation_id=operation,occurred_at=seen,proof="correlated_run")
        assert observed["state"]=="completed"
    seed = {"vendors":[],"filaments":[{"id":1,"weight":100}],"spools":[{"id":7,"filament_id":1,
            "registered":"birth","initial_weight":100,"remaining_weight":100}]}
    source = dict(seed["spools"][0])
    db_path = tmp_path/"inventory.db"
    if backend=="native":
        with closing(sqlite3.connect(db_path)) as db:
            import_inventory(db,**seed)
    writes = []

    lookup_down = False

    def request(_client, method, path, body=None):
        if lookup_down and method=="GET":
            raise OSError("fixture spool lookup unavailable")
        if backend=="native":
            with closing(sqlite3.connect(db_path)) as db:
                inventory = NativeInventory(db)
                if method=="GET":
                    return inventory.get_spool(7)
                assert method=="PUT" and path=="spool/7/use"
                writes.append(body["use_weight"])
                return inventory.record_usage(7,body["use_weight"])
        if method=="GET":
            return dict(source)
        assert method=="PUT" and path=="spool/7/use"
        writes.append(body["use_weight"])
        source["remaining_weight"]-=body["use_weight"]
        return dict(source)

    monkeypatch.setattr(InventoryClient,"_request",request)
    port = inventory_provider(inventory_backends.configured_client(cfg))
    spool = port.get_spool(7)
    if family=="bambu":
        printer = SimpleNamespace(name="test machine",serial=pid,model="H2D")
        blank_map = SimpleNamespace(calibrated=False)
        usage._apply_settlement_plan(pid,printer,"part","finished",[({"id":0},10.0,0,"A1","fixture",True)],
            blank_map,{usage.status.location(printer.name,"A1"):[spool]},None,inventory_backends.configured_client(cfg),False)
    else:
        port.record_usage(7,10)
        job = {"job_id":"run-42","end_time":seen.timestamp(),"status":"completed","metadata":{"filament_weight_total":10}}
        klipper_usage.record(pid,job,7,spool=spool,origin=inventory_identity.observation(spool))
        klipper_usage.record(pid,job,7,spool=spool,origin=inventory_identity.observation(spool))
    rows = []
    refs, _ = external_runs._references(family,pid,0,rows)
    assert len(rows)==len(refs)==1
    # Use the actual reader's ID/run, with receipt admission time after enrollment.
    owner.execute("INSERT INTO production.usage_receipt VALUES(%s,%s,1,%s,%s,%s,%s)",
                  (user,pid,family,refs[0]["id"],refs[0]["run"],datetime.fromtimestamp(refs[0]["at"],timezone.utc)))
    def queue():
        with pg_store["service"].read.user(token,consistency="fresh") as (tx,_):
            result=production_usage.page(tx,None,100)
            assert result["outcome"]=="ok"
            return result["items"]

    lookup_down = True
    usage_links.import_batch(pg_store["service"].write,cfg,pid,1,epoch,enrollment,family,rows)
    assert [item["status"] for item in queue()]==["unverified"]
    lookup_down = False
    for _ in range(2):
        usage_links.import_batch(pg_store["service"].write,cfg,pid,1,epoch,enrollment,family,rows)
    evidence_id,status = owner.execute("SELECT evidence_id,status FROM production.usage_source "
                                      "WHERE status<>'unverified'").fetchone()
    assert status==("writer_confirmed" if family=="bambu" else "reported_estimate")
    if family=="bambu":
        with pg_store["service"].write.user(outsider,expected_user_id=other) as (tx,_):
            assert production_usage.resolve(tx,evidence_id,attempt,"review")["outcome"] in {"denied","not_found"}
        for expected in ("ok","existing"):
            with pg_store["service"].write.user(token,expected_user_id=user) as (tx,_):
                assert production_usage.resolve(tx,evidence_id,attempt,"matched terminal settlement")["outcome"]==expected
    usage_links.import_batch(pg_store["service"].write,cfg,pid,1,epoch,enrollment,family,rows)
    assert queue()==[]
    assert owner.execute("SELECT count(*) FROM production.usage_link").fetchone()==(1,)
    quantity,reason = owner.execute("SELECT consumed_g,missing_reason FROM production.usage_input").fetchone()
    assert (quantity,reason)==((Decimal("10"),None) if family=="bambu" else (None,"moonraker_reported_estimate"))
    assert writes==[10] and port.get_spool(7)["remaining_weight"]==90
    dispute_count=owner.execute("SELECT count(*) FROM production.private_event WHERE kind='usage.disputed'").fetchone()
    with owner.transaction(),owner.cursor() as cur:
        assert usage_cutover.activate(cur,1,"native","b"*64,"c"*64,"d"*64,"fixture custody")==2
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",(attempt,)).fetchone()==("uncertain",)
    usage_links.import_batch(pg_store["service"].write,cfg,pid,1,epoch,enrollment,family,rows)
    assert owner.execute("SELECT count(*) FROM production.usage_link").fetchone()==(1,)
    assert writes==[10] and port.get_spool(7)["remaining_weight"]==90
    assert sorted(owner.execute("SELECT status FROM production.usage_source").fetchall())==sorted([("unverified",),(status,)])
    assert queue()==[]
    assert owner.execute("SELECT count(*) FROM production.private_event WHERE kind='usage.disputed'").fetchone()==dispute_count
    with owner.transaction(),owner.cursor() as cur:
        assert usage_cutover.activate(cur,2,backend,selected,"d"*64,"f"*64 if backend=="native" else None,
                                      "fixture custody" if backend=="native" else None)==3
    if family=="klipper":
        for label,when,expected_generation,classification in [
            ("delayed",refs[0]["at"],1,"unverified"),
            ("new-period",datetime.now(timezone.utc).timestamp(),3,"reported_estimate")]:
            late={**rows[0],"id":label,"ended":when}
            owner.execute("INSERT INTO production.usage_receipt VALUES(%s,%s,1,%s,%s,%s,to_timestamp(%s))",
                          (user,pid,family,label,refs[0]["run"],when))
            usage_links.import_batch(pg_store["service"].write,cfg,pid,1,epoch,enrollment,family,[late])
            ident,period,kind=owner.execute("SELECT evidence_id,authority_generation,status FROM production.usage_source "
                                          "WHERE source_id=%s",(label,)).fetchone()
            assert (period,kind)==(expected_generation,classification)
            with pg_store["service"].write.user(token,expected_user_id=user) as (tx,_):
                assert production_usage.resolve(tx,ident,attempt,"same source spool but obsolete captured cost")["outcome"]=="conflict"
        assert owner.execute("SELECT count(*) FROM production.usage_link").fetchone()==(1,)
    linked_event = owner.execute("SELECT event_id FROM production.private_event WHERE source='managed_usage'").fetchone()[0]
    owner.execute("INSERT INTO production.scope_domain VALUES('lab','site','work')")
    for project in ("","another"):
        owner.execute("INSERT INTO production.scope_project_map VALUES(%s,%s,'lab','site','work')",(user,project))
    owner.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','work','')",(user,))
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    with pg_store["service"].read.user(token,consistency="fresh") as (tx,_):
        tx.cur.execute("SELECT event_id FROM v_self.production_event WHERE event_id=%s",(linked_event,))
        assert tx.cur.fetchone()==(linked_event,)
    # The reviewer can still see the printer's new project. Its former job no longer satisfies the complete-job scope.
    owner.execute("UPDATE production.printer_profile SET project_id='another',revision=revision+1 WHERE printer_id=%s",(pid,))
    with pg_store["service"].read.user(token,consistency="fresh") as (tx,_):
        tx.cur.execute("SELECT event_id FROM v_self.production_event WHERE event_id=%s",(linked_event,))
        assert tx.cur.fetchone() is None


def test_the_old_inventory_backend_is_refused_with_the_recovery_line():
    """The 0.7 case of the source test (the old inventory behind the Hub) has no 0.8.0 equivalent: no client is made for it."""
    with pytest.raises(ValueError) as refused:
        inventory_backends.configured_client({**NATIVE,"inventory_backend":OLD["inventory_backend"]})
    assert str(refused.value)==inventory_backends.RECOVERY_LINE


def test_missing_source_weight_and_observed_identity_are_never_deductions():
    row = {"id":"receipt","inventory_authority":"old","spool_id":5,"spool_registered":"m","observe":False}
    current = {"inventory_authority":"old","spool_registered":"m"}
    assert usage_links.evidence(row,"bambu","old",current,1)["status"]=="unknown"
    assert usage_links.evidence({**row,"grams":4},"bambu","old",{**current,"spool_registered":"replaced"},1)["status"]=="identity_mismatch"
    assert usage_links.evidence({**row,"grams":4,"undone":True},"bambu","old",current,1)["status"]=="undone"

def test_cli_capture_import_verify_switch_and_authenticated_remote_writer(pg_store,pg_role_conn,tmp_path,monkeypatch,capsys):
    from contextlib import closing
    import io
    import json
    from pathlib import Path
    import runpy
    import sqlite3
    import ssl
    import sys
    from urllib.parse import urlsplit

    import httpx
    import uvicorn
    from fakes import serving
    from spoolwarden import cli, native_inventory_service, pairing
    from spoolwarden.cli import context
    from spoolwarden.inventory_database import NativeInventory, import_inventory
    from spoolwarden.inventory_client import InventoryClient

    owner = pg_role_conn("sw_owner",autocommit=True)
    cfg = {"modules":{"server":True,"enterprise":True,"print_management":True},"print_management":{"profile":"manual_core"},
           "spoolman_url":inventory_backends.NATIVE_URL,"inventory_backend":"native"}
    config.save(cfg)
    monkeypatch.setattr(context,"_require_root",lambda:True)
    seed = {"vendors":[],"filaments":[{"id":1,"diameter":1.75,"density":1.24}],
            "spools":[{"id":n,"filament_id":1,"initial_weight":100,"registered":"birth-"+str(n)} for n in (7,8)]}
    capture = runpy.run_path(str(Path(__file__).resolve().parents[2]/"tools/capture-inventory.py"))["capture"]
    def origin(url,timeout):
        kind = urlsplit(url).path.rsplit("/",1)[1]
        rows = seed[kind+"s"]
        response = io.BytesIO(json.dumps(rows).encode())
        response.headers = {"x-total-count":str(len(rows))}
        return response
    monkeypatch.setitem(capture.__globals__,"urlopen",origin)
    snapshot=tmp_path/"quiesced.json"
    capture(cfg["spoolman_url"],snapshot)
    native = tmp_path/"native.db"
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB",str(native))
    alternate=tmp_path/"other-native.db"
    wrong_projection=False
    def query(client,method,path,body=None):
        assert method=="GET"
        from starlette.testclient import TestClient
        served = alternate if wrong_projection and path.startswith("spool") else native
        with TestClient(native_inventory_service.create_app(served),base_url="http://localhost") as selected_client:
            response=selected_client.get("/api/v1/"+path)
            response.raise_for_status()
            return response.json()
    monkeypatch.setattr(InventoryClient,"_request",query)
    cmd=["print-management","inventory-authority","--snapshot",str(snapshot),"--expected-generation"]
    def refused(args, message):
        capsys.readouterr()
        assert cli.main(cmd+args)==1
        assert message in " ".join(capsys.readouterr().err.split())

    refused(["0"], "Confirm all writers are quiesced")
    # the old inventory this test once captured first: the capture is refused with the recovery line, nothing is read
    config.save({**cfg,"inventory_backend":OLD["inventory_backend"]})
    refused(["0","--writers-quiesced"], " ".join(inventory_backends.RECOVERY_LINE.split()))
    config.save(cfg)
    with closing(sqlite3.connect(native)) as db:
        import_inventory(db,**json.loads(snapshot.read_bytes()))
    server_cert,client_cert=tmp_path/"server",tmp_path/"client"
    pairing.make_cert("inventory",[],server_cert)
    pairing.make_cert("trusted-writer",[],client_cert)
    proof=["--accept-all-spool-ca","--client-ca",str(client_cert/"cert.pem"),"--custody-reference","lab writer certificate register"]
    refused(["0","--writers-quiesced"], "Supply the dedicated client CA")
    refused(["0","--writers-quiesced"]+proof, "does not attest the reviewed database and running remote writer CA")
    listeners=[]
    monkeypatch.setattr(uvicorn,"run",lambda app,host,port,**options:listeners.append(serving.start(app,**options)))
    monkeypatch.setattr(sys,"argv",["native-inventory",str(native),"--moonraker-bind","127.0.0.1",
        "--server-cert",str(server_cert/"cert.pem"),"--server-key",str(server_cert/"key.pem"),"--client-ca",str(client_cert/"cert.pem")])
    native_inventory_service.main()
    listener,=listeners
    try:
        assert cli.main(cmd+["0","--writers-quiesced"]+proof)==0
        first=owner.execute("SELECT authority_id FROM production.inventory_authority").fetchone()[0]
        uid,_ = _session(owner,"cutover-operator")
        _,attempt,_,_,_,_ = _paused_run(owner,pg_store,uid)
        owner.execute("INSERT INTO production.spool_guard VALUES(%s,'7','birth-7')",(first,))
        owner.execute("INSERT INTO production.material_reservation(attempt_id,owner_id,project_key,channel,authority_id,spool_id,"
                      "registration_marker,authority_generation,mapping_revision,source_revision,remaining_lower_g,reserved_g,"
                      "expires_at,state) VALUES(%s,%s,'',0,%s,'7','birth-7',1,1,'cutover-original',100,10,now()+interval '1 hour','held')",
                      (attempt,uid,first))
        assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",(attempt,)).fetchone()==("held",)
        inventory_identity.rotate(cfg)      # a replacement database at the same endpoint: a new dataset selection
        refused(["0","--writers-quiesced"]+proof, "Inventory generation changed")
        bad=proof.copy()
        bad[2]=str(server_cert/"cert.pem")
        refused(["1","--writers-quiesced"]+bad, "does not attest the reviewed database and running remote writer CA")
        with closing(sqlite3.connect(alternate)) as db:
            import_inventory(db,**json.loads(snapshot.read_bytes()))
            NativeInventory(db).record_usage(7,30)
        wrong_projection=True
        refused(["1","--writers-quiesced"]+proof, "selected inventory differs from the quiesced capture")
        assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",(attempt,)).fetchone()==("held",)
        assert owner.execute("SELECT generation FROM production.inventory_authority").fetchone()==(1,)
        wrong_projection=False
        assert cli.main(cmd+["1","--writers-quiesced"]+proof)==0
        assert owner.execute("SELECT generation,authority_id<>%s FROM production.inventory_authority",(first,)).fetchone()==(2,True)
        assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",(attempt,)).fetchone()==("uncertain",)
        assert owner.execute("SELECT previous_authority,writer_trust,length(ca_fingerprint),custody_reference "
                             "FROM production.inventory_epoch_review WHERE generation=2").fetchone()==(
                                 first,"dedicated_ca_all_spools",64,"lab writer certificate register")
        tls=ssl.create_default_context(cafile=str(server_cert/"cert.pem"))
        url=f"https://localhost:{listener.port}/api/v1/spool"
        with httpx.Client(verify=tls,trust_env=False) as anon,pytest.raises(httpx.TransportError):
            anon.get(url+"/7")
        tls.load_cert_chain(client_cert/"cert.pem",client_cert/"key.pem")
        with httpx.Client(verify=tls,trust_env=False) as client:
            for spool in (7,8):
                assert client.put(f"{url}/{spool}/use",json={"use_length":1000}).json()=={"id":spool}
        with closing(sqlite3.connect(native)) as db:
            assert [NativeInventory(db).get_spool(n)["remaining_weight"] for n in (7,8)]==[97.017,97.017]
    finally:
        listener.stop()

def test_mounted_usage_queue_runs_as_scoped_reader(uploads):
    call, owner, operator, _, viewer = uploads
    allowed = call(operator,"GET","reconciliation")
    assert allowed.status_code==200, allowed.text
    assert allowed.json()=={"outcome":"ok","items":[]}
    assert call(viewer,"GET","reconciliation").status_code==403
    assert owner.execute("SELECT has_schema_privilege('sw_service_r','api','USAGE'), "
                         "has_function_privilege('sw_service_r','ctx.production_usage_page(uuid,integer)','EXECUTE'), "
                         "has_table_privilege('sw_service_r','production.usage_source','SELECT')").fetchone()==(False,True,False)
