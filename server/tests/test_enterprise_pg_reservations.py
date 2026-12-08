"""Admission races and source continuity against the restricted database roles."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

from psycopg.types.json import Jsonb

from spoolwarden import config, inventory_identity
from spoolwarden.enterprise.store.repos import production_reservations as repo
from spoolwarden.plugins.print_management import admission_anchor, reservations
from spoolwarden.inventory_client import InventoryClient
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_manual_storage import _plan


def _ready_assignment(owner, pg_store, uid, monkeypatch, *, remaining=160, power=700, budget=1500, allowance=100,
                      color_hex="000000", material_channels=None, review_channels=None):
    cfg = config.load()
    authority = inventory_identity.authority_id(cfg)
    epoch = owner.execute("UPDATE production.control SET admission_epoch=coalesce(admission_epoch,gen_random_uuid()),"
                          "admission_open=true,recovery_hold=false RETURNING admission_epoch").fetchone()[0]
    monkeypatch.setattr(admission_anchor,"read",lambda:epoch)
    stock = {"id":7,"registered":"birth","location":"A1","remaining_weight":remaining,"initial_weight":1000,
             "used_weight":1000-remaining,"archived":False,"last_used":"","filament":{"material":"PETG","color_hex":color_hex}}
    def fetch(client,method,path,body=None):
        assert method=="GET" and path=="spool?allow_archived=true", (method,path)
        return [dict(stock)]
    monkeypatch.setattr(InventoryClient,"_request",fetch)
    owner.execute("INSERT INTO production.inventory_authority(authority_id,backend,generation,snapshot_digest) "
                  "VALUES(%s,'spoolman',1,%s) ON CONFLICT DO NOTHING",(authority,"f"*64))
    plate,approval,qualification,printer = _plan(owner,uid)
    job,artifact = owner.execute("UPDATE production.plate SET state='queued',source_index=1 WHERE plate_id=%s "
                                 "RETURNING job_id,artifact_id",(plate,)).fetchone()
    ref = owner.execute("INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,"
                        "manifest_digest,quarantined,parser_manifest) VALUES(%s,%s,'','qualified/p2','v1',%s,false,%s) RETURNING reference_id",
                        (artifact,uid,"2"*64,Jsonb({"disposition":"validated"}))).fetchone()[0]
    approval = owner.execute("INSERT INTO production.artifact_approval(reference_id,artifact_id,owner_id,project_key,reviewer_id,"
                             "configuration_digest,configuration_revision,policy_revision,expires_at) VALUES(%s,%s,%s,'',%s,%s,1,"
                             "'v1',now()+interval '1 hour') RETURNING approval_id",(ref,artifact,uid,uid,"1"*64)).fetchone()[0]
    payload = {"schema_version":2,"artifact_id":str(artifact),"plates":[{"plate_index":1,"copies":1,
               "material_channels":material_channels or [{"channel":0,"material":"PETG","color":"black","estimated_print_g":120,"estimated_purge_g":15}]}]}
    digest = owner.execute("SELECT production.job_fingerprint(%s,'','hub')",(Jsonb(payload),)).fetchone()[0]
    owner.execute("UPDATE production.job SET request_payload=%s,request_digest=%s,reference_id=%s,destination='hub' "
                  "WHERE job_id=%s",(Jsonb(payload),digest,ref,job))
    key = uuid4()
    ctx = owner.execute("INSERT INTO production.admission_context(origin_epoch,owner_id,project_key,operation,destination,"
                        "submission_key,request_digest,normalization_version,issued_at,expires_at) VALUES(%s,%s,'','submit','hub',"
                        "%s,%s,1,now(),now()+interval '1 hour') RETURNING context_id",(epoch,uid,key,digest)).fetchone()[0]
    owner.execute("INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,origin_epoch,context_id,"
                  "request_digest,job_id,original_outcome,recorded_at,retain_until) VALUES(%s,'','submit',%s,%s,%s,%s,%s,'held',now(),"
                  "now()+interval '13 months')",(uid,key,epoch,ctx,digest,job))
    owner.execute("INSERT INTO production.job_review(job_id,action,actor,reason,digest,revision,evidence,expires_at) "
                  "VALUES(%s,'approve','independent-reviewer','reviewed',%s,1,'{}',now()+interval '1 hour')",(job,digest))
    snapshot = {"configuration":"1"*64,"tool":"T0","slot":"A1","mapping":"map/1","physical_revision":"fixture/1"}
    owner.execute("INSERT INTO production.printer_guard(printer_id,generation,ready_snapshot,ready_report,ready_enrollment) "
                  "VALUES(%s,1,%s,clock_timestamp(),(SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' "
                  "AND target_id=%s))",(printer,Jsonb(snapshot),printer))
    circuit = uuid4()
    owner.execute("INSERT INTO production.circuit_profile(circuit_id,revision,usable_budget_w,external_allowance_w,member_list_complete,"
                  "reviewer_id) VALUES(%s,1,%s,%s,true,'site')",(circuit,budget,allowance))
    owner.execute("INSERT INTO production.circuit_binding(circuit_id,revision,member_id,printer_id,active,max_input_w) "
                  "VALUES(%s,1,'press',%s,true,%s)",(circuit,printer,power))
    owner.execute("INSERT INTO production.circuit_guard VALUES(%s,1)",(circuit,))
    checks = "dialect build_volume plate nozzle tools temperatures chamber material site_calendar operator_constraints".split()
    document = {"qualification_id":str(qualification),"artifact_id":str(artifact),"source_index":1,"expected_revision":0,
                "authority":authority,"generation":1,"snapshot":snapshot,
                "channels":review_channels or [{"channel":0,"spool_id":"7","marker":"birth",
                "slot":"A1","location":"A1","color":"black","color_hex":"000000","uncertainty_g":0}],
                "requirements":dict.fromkeys(checks,"fixture-measurement"),"reviewer":"fixture-tech","evidence":"signed review",
                "valid_until":datetime.now(timezone.utc)+timedelta(hours=1)}
    with owner.transaction(),owner.cursor() as cur:
        reservations.review(cur,document)
    def set_remaining(grams):
        stock.update(remaining_weight=grams,used_weight=1000-grams)
    return plate,{"printer_id":printer,"qualification_id":str(qualification),"approval_id":str(approval),
                  "attempt_id":str(uuid4()),"revision":1},set_remaining


def test_concurrent_spool_admission_is_atomic(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    claims = []
    for name in ("reservation-east","reservation-west"):
        uid,token = _session(owner,name)
        plate,body,_ = _ready_assignment(owner,pg_store,uid,monkeypatch)
        args = (plate,body["printer_id"],body["qualification_id"],body["approval_id"],body["attempt_id"],1)
        with writer.user(token,expected_user_id=uid) as (tx,_):
            plan = repo.plan(tx,*args)
        assert plan["outcome"]=="ok", plan
        sources = reservations.refresh(plan,config.load(),writer)
        assert sources is not None
        claims.append((uid,token,args,plan,admission_anchor.read(),sources))
    barrier = Barrier(2)
    def race(claim):
        uid,token,args,plan,epoch,sources = claim
        with writer.user(token,expected_user_id=uid) as (tx,_):
            barrier.wait(timeout=10)
            return repo.assign(tx,*args,plan,epoch,sources)
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(race,claims))
    assert sorted(r["outcome"] for r in outcomes)==["held","ok"],outcomes
    assert next(r for r in outcomes if r["outcome"]=="held")["reason_code"]=="material_shortage"
    assert owner.execute("SELECT count(*),sum(reserved_g) FROM production.material_reservation").fetchone()==(1,148.5)
    assert owner.execute("SELECT count(*) FROM production.execution_claim").fetchone()==(1,)
    assert owner.execute("SELECT count(*) FROM production.command_intent").fetchone()==(0,)


def _plan_and_assign(writer, token, uid, plate, body):
    args = (plate,body["printer_id"],body["qualification_id"],body["approval_id"],body["attempt_id"],body["revision"])
    with writer.user(token,expected_user_id=uid) as (tx,_):
        plan = repo.plan(tx,*args)
    if plan["outcome"]!="ok":
        return plan
    sources = reservations.refresh(plan,config.load(),writer)
    if sources is None:
        return {"outcome":"conflict"}
    with writer.user(token,expected_user_id=uid) as (tx,_):
        return repo.assign(tx,*args,plan,admission_anchor.read(),sources)


def test_at071_authority_cutover_and_anchor_change_hold_admission(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-cutover")
    plate,body,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=300)
    args = (plate,body["printer_id"],body["qualification_id"],body["approval_id"],body["attempt_id"],1)
    with writer.user(token,expected_user_id=uid) as (tx,_):
        plan = repo.plan(tx,*args)
    assert plan["outcome"]=="ok"

    # Anchor change after plan must return recovery_hold, never material_unavailable.
    monkeypatch.setattr(admission_anchor,"read",lambda:uuid4())
    held_anchor = reservations.assign((token,uid),plate,revision=1,printer_id=body["printer_id"],
                                      qualification_id=body["qualification_id"],approval_id=body["approval_id"],
                                      attempt_id=body["attempt_id"])
    assert held_anchor=={"outcome":"held","reason_code":"recovery_hold"}

    # Inventory authority generation cutover holds admission with mapping_required and performs no silent reassignment.
    owner.execute("UPDATE production.inventory_authority SET generation=2 WHERE singleton")
    with writer.user(token,expected_user_id=uid) as (tx,_):
        cutover = repo.plan(tx,*args)
    assert cutover=={"outcome":"held","reason_code":"mapping_required"}
    assert owner.execute("SELECT count(*) FROM production.material_reservation").fetchone()==(0,)


def test_at071_unproven_delta_marks_uncertain_and_blocks(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-uncertain")
    plate1,body1,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=400)
    assert _plan_and_assign(writer,token,uid,plate1,body1)["outcome"]=="ok"

    # Second plate on the same spool before any external edit.
    plate2,body2,set_remaining = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=400)
    # Reuse the same spool in Spoolman with an unproven external mass deduction (no writer_confirmed receipt).
    set_remaining(350)
    held = _plan_and_assign(writer,token,uid,plate2,body2)
    assert held=={"outcome":"held","reason_code":"material_shortage"}
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body1["attempt_id"],)).fetchone()==("uncertain",)
    assert owner.execute("SELECT uncertain_count FROM production.spool_guard WHERE spool_id='7'").fetchone()==(1,)


def test_at071_marker_change_marks_uncertain_and_blocks(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-marker-change")
    # Registration marker change also marks held reservations uncertain and holds subsequent admission.
    plate3,body3,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=400)
    assert _plan_and_assign(writer,token,uid,plate3,body3)["outcome"]=="ok"
    def moved_marker(client,method,path,body=None):
        return [{"id":7,"registered":"re-tagged","location":"A1","remaining_weight":400,"initial_weight":1000,
                 "used_weight":600,"archived":False,"last_used":"","filament":{"material":"PETG","color_hex":"000000"}}]
    monkeypatch.setattr(InventoryClient,"_request",moved_marker)
    plate4,body4,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=400)
    # Restore moved_marker since _ready_assignment overwrites Spoolman._request.
    monkeypatch.setattr(InventoryClient,"_request",moved_marker)
    held_marker = _plan_and_assign(writer,token,uid,plate4,body4)
    assert held_marker=={"outcome":"held","reason_code":"material_unavailable"}
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body3["attempt_id"],)).fetchone()==("uncertain",)


def test_at071_writer_confirmed_settlement_with_source_update_settles_consumed(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-settle")
    plate,body,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=300)
    assert _plan_and_assign(writer,token,uid,plate,body)["outcome"]=="ok"

    cfg = config.load()
    authority = inventory_identity.authority_id(cfg)
    observed_at = datetime.now(timezone.utc)
    evidence_id = owner.execute(
        "INSERT INTO production.usage_source(owner_id,project_key,printer_id,registry_generation,enrollment,event_epoch,"
        "family,source_id,source_revision,observed_at,authority_id,authority_generation,spool_id,registration_marker,"
        "reported_g,status) VALUES(%s,'',%s,1,1,gen_random_uuid(),'spoolman','ev-1',%s,%s,%s,1,'7','birth',135,'writer_confirmed') "
        "RETURNING evidence_id",
        (uid,body["printer_id"],"a"*64,observed_at,authority),
    ).fetchone()[0]
    usage_id = owner.execute(
        "INSERT INTO production.usage_input(attempt_id,owner_id,project_key,authority_id,source_key,source_revision,"
        "observed_at,recorded_at,consumed_g,provisional_until,retain_until) VALUES(%s,%s,'',%s,'src-1',%s,%s,%s,135,"
        "%s,%s) RETURNING usage_id",
        (body["attempt_id"],uid,authority,"b"*64,observed_at,observed_at,
         observed_at+timedelta(days=7),observed_at+timedelta(days=400)),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO production.usage_link(evidence_id,attempt_id,owner_id,project_key,usage_id) VALUES(%s,%s,%s,'',%s)",
        (evidence_id,body["attempt_id"],uid,usage_id),
    )

    # Real deduction updates remaining_weight by exact proven amount AND advances last_used (source_update).
    def settled_stock(client,method,path,req_body=None):
        return [{"id":7,"registered":"birth","location":"A1","remaining_weight":165,"initial_weight":1000,
                 "used_weight":835,"archived":False,"last_used":"2026-12-06T00:05:00Z",
                 "filament":{"material":"PETG","color_hex":"000000"}}]
    monkeypatch.setattr(InventoryClient,"_request",settled_stock)
    args = (plate,body["printer_id"],body["qualification_id"],body["approval_id"],body["attempt_id"],1)
    # Refresh stock via repo.sample directly as the inventory capture task.
    revision = "c"*64
    stock_payload = reservations._stock(inventory_identity.ObservedSpool(settled_stock(None,"GET","")[0], authority),
                                        {"spool_id":"7","marker":"birth","location":"A1","channel":0,"uncertainty_g":0},
                                        {"A1":1},authority,None)
    assert stock_payload["lower_g"] == "165.000"
    with writer.task("production_cost_capture") as tx:
        assert repo.sample(tx,authority,1,"7","birth",datetime.now(timezone.utc),revision,stock_payload) is True
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body["attempt_id"],)).fetchone()==("consumed",)
    assert owner.execute("SELECT outstanding_g,uncertain_count FROM production.spool_guard WHERE spool_id='7'").fetchone()==(0,0)


def test_at071_sealed_duplicate_location_and_review_cli_invalidation(uploads, pg_store, monkeypatch, tmp_path, capsys):
    import json
    from types import SimpleNamespace
    import pytest
    from spoolwarden import storage
    from spoolwarden.cli import context

    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-cli")
    plate,body,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=300)

    review_row = owner.execute(
        "SELECT qualification_id,artifact_id,source_index,authority_id,authority_generation,snapshot,requirements "
        "FROM production.material_load_review ORDER BY revision DESC LIMIT 1"
    ).fetchone()
    def _review_doc(expected_revision, location, color_hex="000000"):
        return {
            "qualification_id":str(review_row[0]),"artifact_id":str(review_row[1]),"source_index":review_row[2],
            "expected_revision":expected_revision,"authority":review_row[3],"generation":review_row[4],"snapshot":review_row[5],
            "channels":[{"channel":0,"spool_id":"7","marker":"birth","slot":"A1","location":location,
                         "color":"black","color_hex":color_hex,"uncertainty_g":0}],
            "requirements":review_row[6],"reviewer":"cli-tech","evidence":"cli-re-review",
            "valid_until":datetime.now(timezone.utc)+timedelta(hours=1),
        }

    # Sealed location must be rejected as location_unverified.
    sealed_name = storage.current().sealed_location().name
    def sealed_fetch(client,method,path,req_body=None):
        return [{"id":7,"registered":"birth","location":sealed_name,"remaining_weight":300,"initial_weight":1000,
                 "used_weight":700,"archived":False,"filament":{"material":"PETG","color_hex":"000000"}}]
    monkeypatch.setattr(InventoryClient,"_request",sealed_fetch)
    # Insert revision 2 pointing to sealed_name so entry["location"] matches, yet _stock still rejects sealed location.
    with owner.transaction(), owner.cursor() as cur:
        reservations.review(cur, _review_doc(1, sealed_name))
    assert _plan_and_assign(writer,token,uid,plate,body)=={"outcome":"held","reason_code":"material_unavailable"}

    # Duplicate location across two unarchived spools must be rejected.
    def dup_fetch(client,method,path,req_body=None):
        return [{"id":7,"registered":"birth","location":"A1","remaining_weight":300,"initial_weight":1000,
                 "used_weight":700,"archived":False,"filament":{"material":"PETG","color_hex":"000000"}},
                {"id":8,"registered":"other","location":"A1","remaining_weight":300,"initial_weight":1000,
                 "used_weight":700,"archived":False,"filament":{"material":"PETG","color_hex":"000000"}}]
    monkeypatch.setattr(InventoryClient,"_request",dup_fetch)
    with owner.transaction(), owner.cursor() as cur:
        reservations.review(cur, _review_doc(2, "A1"))
    assert _plan_and_assign(writer,token,uid,plate,body)=={"outcome":"held","reason_code":"material_unavailable"}

    # Restore valid single spool and assign plate so we have a held reservation to invalidate on re-review.
    def ok_fetch(client,method,path,req_body=None):
        return [{"id":7,"registered":"birth","location":"A1","remaining_weight":300,"initial_weight":1000,
                 "used_weight":700,"archived":False,"filament":{"material":"PETG","color_hex":"000000"}}]
    monkeypatch.setattr(InventoryClient,"_request",ok_fetch)
    assert _plan_and_assign(writer,token,uid,plate,body)["outcome"]=="ok"

    # Re-review via review-material CLI (revision 4) normalizes color_hex and marks prior held reservation uncertain.
    doc = {**_review_doc(3, "A1", color_hex="#0a1b2c"),
           "valid_until":(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}
    review_file = tmp_path/"review.json"
    review_file.write_text(json.dumps(doc),encoding="utf-8")
    monkeypatch.setattr(context,"_require_root",lambda:True)
    assert reservations.review_command(SimpleNamespace(file=str(review_file)))==0
    out = json.loads(capsys.readouterr().out)
    assert "review_id" in out
    stored_channels = owner.execute("SELECT channels FROM production.material_load_review WHERE review_id=%s",
                                    (out["review_id"],)).fetchone()[0]
    assert stored_channels[0]["color_hex"]=="0A1B2C"
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body["attempt_id"],)).fetchone()==("uncertain",)


def test_observe_stock_rejects_non_numeric_lower_g_and_negative_mass_terms(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-guards")
    plate,body,_ = _ready_assignment(
        owner,pg_store,uid,monkeypatch,remaining=300,
        material_channels=[{"channel":0,"material":"PETG","color":"black","estimated_print_g":-10,"estimated_purge_g":50}],
    )

    # Non-numeric lower_g raises invalid_stock_payload instead of raw 22P02.
    cfg = config.load()
    authority = inventory_identity.authority_id(cfg)
    import pytest
    from spoolwarden.enterprise import store
    with pytest.raises(store.StoreError, match="invalid_stock_payload"):
        with writer.task("production_cost_capture") as tx:
            repo.sample(tx,authority,1,"7","birth",datetime.now(timezone.utc),"d"*64,{"lower_g":"not-a-number"})

    # Negative individual mass term holds admission even when sum > 0.
    assert _plan_and_assign(writer,token,uid,plate,body)=={"outcome":"held","reason_code":"material_unavailable"}


def test_multi_channel_shared_spool_aggregates_reserved_mass(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"multi-channel-spool")
    plate,body,set_remaining = _ready_assignment(
        owner,pg_store,uid,monkeypatch,remaining=150,
        material_channels=[
            {"channel":0,"material":"PETG","color":"black","estimated_print_g":80,"estimated_purge_g":10},
            {"channel":1,"material":"PETG","color":"black","estimated_print_g":80,"estimated_purge_g":10},
        ],
        review_channels=[
            {"channel":0,"spool_id":"7","marker":"birth","slot":"A1","location":"A1","color":"black","color_hex":"000000","uncertainty_g":0},
            {"channel":1,"spool_id":"7","marker":"birth","slot":"A1","location":"A1","color":"black","color_hex":"000000","uncertainty_g":0},
        ],
    )

    # Each channel needs 100g (fits 150g individually), but aggregated 200g > 150g -> material_shortage.
    assert _plan_and_assign(writer,token,uid,plate,body)=={"outcome":"held","reason_code":"material_shortage"}

    # With 210g available, aggregated 200g fits and creates 2 reservation rows.
    set_remaining(210)
    assert _plan_and_assign(writer,token,uid,plate,body)["outcome"]=="ok"
    assert owner.execute("SELECT count(*),sum(reserved_g) FROM production.material_reservation WHERE attempt_id=%s",
                         (body["attempt_id"],)).fetchone()==(2,200)


def test_at071_transient_null_lower_g_preserves_baseline_and_settles_consumed(uploads, pg_store, monkeypatch):
    _,owner,*_ = uploads
    writer = pg_store["service"].write
    uid,token = _session(owner,"at071-transient-null")
    plate,body,_ = _ready_assignment(owner,pg_store,uid,monkeypatch,remaining=300)
    assert _plan_and_assign(writer,token,uid,plate,body)["outcome"]=="ok"

    cfg = config.load()
    authority = inventory_identity.authority_id(cfg)
    observed_at = datetime.now(timezone.utc)
    evidence_id = owner.execute(
        "INSERT INTO production.usage_source(owner_id,project_key,printer_id,registry_generation,enrollment,event_epoch,"
        "family,source_id,source_revision,observed_at,authority_id,authority_generation,spool_id,registration_marker,"
        "reported_g,status) VALUES(%s,'',%s,1,1,gen_random_uuid(),'spoolman','ev-null',%s,%s,%s,1,'7','birth',135,'writer_confirmed') "
        "RETURNING evidence_id",
        (uid,body["printer_id"],"a"*64,observed_at,authority),
    ).fetchone()[0]
    usage_id = owner.execute(
        "INSERT INTO production.usage_input(attempt_id,owner_id,project_key,authority_id,source_key,source_revision,"
        "observed_at,recorded_at,consumed_g,provisional_until,retain_until) VALUES(%s,%s,'',%s,'src-null',%s,%s,%s,135,"
        "%s,%s) RETURNING usage_id",
        (body["attempt_id"],uid,authority,"b"*64,observed_at,observed_at,
         observed_at+timedelta(days=7),observed_at+timedelta(days=400)),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO production.usage_link(evidence_id,attempt_id,owner_id,project_key,usage_id) VALUES(%s,%s,%s,'',%s)",
        (evidence_id,body["attempt_id"],uid,usage_id),
    )

    settled_spool = {"id":7,"registered":"birth","location":"A1","remaining_weight":165,"initial_weight":1000,
                     "used_weight":835,"archived":False,"last_used":"2026-12-06T00:05:00Z",
                     "filament":{"material":"PETG","color_hex":"000000"}}
    settled_payload = reservations._stock(
        inventory_identity.ObservedSpool(settled_spool,authority),
        {"spool_id":"7","marker":"birth","location":"A1","channel":0,"uncertainty_g":0},
        {"A1":1},authority,None,
    )
    assert settled_payload["lower_g"]=="165.000"
    transient_payload = {**settled_payload,"lower_g":None}

    # Transient lower_g=None observation marks the held reservation uncertain while preserving the prior baseline.
    with writer.task("production_cost_capture") as tx:
        assert repo.sample(tx,authority,1,"7","birth",datetime.now(timezone.utc),"d"*64,transient_payload) is True
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body["attempt_id"],)).fetchone()==("uncertain",)
    assert owner.execute("SELECT uncertain_count FROM production.spool_guard WHERE spool_id='7'").fetchone()==(1,)

    # Subsequent valid observation matching the writer_confirmed deduction settles to consumed.
    with writer.task("production_cost_capture") as tx:
        assert repo.sample(tx,authority,1,"7","birth",datetime.now(timezone.utc),"e"*64,settled_payload) is True
    assert owner.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                         (body["attempt_id"],)).fetchone()==("consumed",)
    assert owner.execute("SELECT outstanding_g,uncertain_count FROM production.spool_guard WHERE spool_id='7'").fetchone()==(0,0)


from test_print_management_uploads import uploads  # Mounted activation and verified enterprise sessions.
