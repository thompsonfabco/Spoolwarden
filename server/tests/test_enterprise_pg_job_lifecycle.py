"""PM-203 lifecycle guard, correlated observation and bounded submission identity regressions."""
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from spoolwarden import config
from spoolwarden.enterprise.store.repos import production_jobs as jobs
from spoolwarden.plugins.print_management import admission_anchor
from test_enterprise_pg_manual_storage import _plan
from test_print_management_admission_anchor import host
from test_print_management_ownership import _login


def _session(owner,name,role="operator"):
    with owner.transaction(),owner.cursor() as cur:
        uid,token = _login(cur,name,role)
    return uid,hashlib.sha256(token.encode()).digest()


def test_every_edge_requires_its_actual_predicate(pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    rows = owner.execute("SELECT machine,from_state,to_state,guard FROM production.lifecycle_edge "
                         "ORDER BY machine COLLATE \"C\",from_state COLLATE \"C\",to_state COLLATE \"C\"").fetchall()
    assert hashlib.sha256("\n".join("|".join(row) for row in rows).encode()).hexdigest() == (
        "7139667744d1eed8851789472965bfc78d9b981aa1011848e422659d173c4989")
    assert {machine:sum(row[0]==machine for row in rows) for machine in ("plate","attempt","command")} == {
        "plate":23,"attempt":32,"command":15}
    for machine,start,end,rule in rows:
        def matches(facts):
            return owner.execute("SELECT production.edge_matches(%s,%s,%s,%s)",(machine,start,end,facts)).fetchone()[0]
        assert not matches([])
        for alternative in rule.split(" OR "):
            atoms = alternative.split(" AND ")
            positive = [a for a in atoms if not a.startswith("NOT ")]
            assert matches(positive)
            for missing in positive:
                assert not matches([a for a in positive if a!=missing])
            for negative in (a[4:] for a in atoms if a.startswith("NOT ")):
                assert not matches(positive+[negative])
            with pytest.raises(psycopg.errors.CheckViolation):
                owner.execute("SELECT production.record_edge(%s,%s,%s,%s,1,'fixture',%s,'{}')",
                              (machine,uuid4(),start,end,positive))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg_role_conn("sw_service_w").execute("SELECT production.record_edge('attempt',%s,'paused','failed',2,"
                                               "'user',ARRAY['correlated_run_failed','terminal_identity_proven'],'{}')",(uuid4(),))


def test_submit_receipts_and_expired_contexts(host,pg_store,pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    with owner.transaction(),owner.cursor() as cur:
        epoch = admission_anchor.prepare(cur)
    owner.execute("UPDATE production.control SET admission_open=true")
    uid,token = _session(owner,"jo-submit")
    other,other_token = _session(owner,"jo-other")
    digest = "a"*64
    artifact = owner.execute("INSERT INTO production.artifact(owner_id,digest,byte_length) VALUES(%s,%s,8) RETURNING artifact_id",
                             (uid,digest)).fetchone()[0]
    owner.execute("INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,"
                  "manifest_digest,quarantined,parser_manifest) VALUES(%s,%s,'','quarantine/1','1',%s,false,%s)",
                  (artifact,uid,digest,Jsonb({"disposition":"validated","policy_revision":1})))
    key = uuid4()
    payload = {"schema_version":2,"artifact_id":str(artifact),"approval_required":False,
               "plates":[{"plate_index":1,"copies":2}]}
    def run(fn,**args):
        with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
            return fn(tx,**args)
    base = dict(project="",destination="hub",key=key,payload=payload)
    context = run(jobs.new_context,**base)["admission_context_id"]
    result = run(jobs.submit,**base,context=context,epoch=epoch)
    assert result["outcome"] == "created" and result["counts"] == {"awaiting_approval":2}
    assert result["approval_required"] and run(jobs.submit,**base,context=context,epoch=epoch)["job_id"] == result["job_id"]
    for field,value in (("destination","changed"),("request_digest","x"*64),("request_payload",Jsonb({"changed":True}))):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner.execute("UPDATE production.job SET "+field+"=%s WHERE job_id=%s",(value,result["job_id"]))
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE production.plate SET expected_quantity=7 WHERE job_id=%s",(result["job_id"],))
    assert run(jobs.submit,**{**base,"payload":{**payload,"approved":True}},context=context,epoch=epoch)["outcome"] == "conflict"
    stale = uuid4()
    missed = run(jobs.submit,**{**base,"key":stale},context=uuid4(),epoch=uuid4())
    assert missed["outcome"] == "submission_reconciliation_required" and missed["reconciliation_id"]
    assert missed == run(jobs.submit,**{**base,"key":stale},context=uuid4(),epoch=uuid4())
    with pg_store["service"].read.user(other_token) as (tx,_):
        assert jobs.reconciliation(tx,key=stale)["items"] == []
    assert owner.execute("SELECT count(*) FROM production.job").fetchone() == (1,)
    assert owner.execute("SELECT count(DISTINCT plate_id) FROM production.plate").fetchone() == (2,)
    cancelled = run(jobs.change,job_id=result["job_id"],action="cancel",revision=1,reason="orders withdrawn")
    assert cancelled["counts"] == {"cancelled":2}
    with pg_store["service"].read.user(token) as (tx,_):
        detail = jobs.detail(tx,result["job_id"])
    assert (detail["requested_quantity"],detail["pending_quantity"],detail["open_quantity"]) == (2,0,0)


def test_receipt_archival_13_month_hold_and_final_prune(host,pg_store,pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    uid,token = _session(owner,"jo-archive")
    with owner.transaction(),owner.cursor() as cur:
        epoch = admission_anchor.prepare(cur)
    owner.execute("UPDATE production.control SET admission_open=true")
    plate,_,_,_ = _plan(owner,uid)
    job,artifact = owner.execute("SELECT job_id,artifact_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()
    payload = {"schema_version":2,"artifact_id":str(artifact),"plates":[{"plate_index":1,"copies":1}]}
    key = uuid4()
    finger = owner.execute("SELECT production.job_fingerprint(%s,'','hub')",(Jsonb(payload),)).fetchone()[0]
    context = owner.execute("INSERT INTO production.admission_context(origin_epoch,owner_id,project_key,operation,destination,"
        "submission_key,request_digest,normalization_version,issued_at,expires_at) VALUES(%s,%s,'','submit','hub',%s,%s,"
        "1,now()-interval '15 months',now()-interval '14 months 1 day') RETURNING context_id",(epoch,uid,key,finger)).fetchone()[0]
    receipt = owner.execute("INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,"
        "origin_epoch,context_id,request_digest,job_id,original_outcome,recorded_at,retain_until) "
        "VALUES(%s,'','submit',%s,%s,%s,%s,%s,'held',now()-interval '15 months',now()-interval '1 month') RETURNING receipt_id",
        (uid,key,epoch,context,finger,job)).fetchone()[0]
    def retention(prune):
        with pg_store["service"].write.task("production_receipt_retention") as tx:
            return jobs.retain_receipt(tx,receipt,prune=prune)["outcome"]
    def submit(request):
        with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
            return jobs.submit(tx,project="",destination="hub",key=key,payload=request,context=context,epoch=epoch)
    assert retention(False)=="held"  # An unresolved plate protects history even past 13 months.
    owner.execute("UPDATE production.plate SET state='cancelled' WHERE plate_id=%s",(plate,))
    assert retention(False)=="archived"
    assert owner.execute("SELECT 1 FROM production.idempotency_receipt WHERE receipt_id=%s",(receipt,)).fetchone() is None
    assert submit(payload)["receipt_id"]==str(receipt)
    assert submit({**payload,"approved":True})["outcome"]=="conflict"
    owner.execute("UPDATE production.job SET recovery_held=true WHERE job_id=%s",(job,))
    assert retention(True)=="held"
    owner.execute("UPDATE production.job SET recovery_held=false WHERE job_id=%s",(job,))
    assert retention(True)=="pruned"
    assert submit(payload)["outcome"]=="submission_reconciliation_required"
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        assert jobs.new_context(tx,project="",destination="hub",key=key,payload=payload)["outcome"]=="submission_reconciliation_required"
    assert owner.execute("SELECT count(*) FROM production.job").fetchone()==(1,)


def _terminal_fact(owner,pg_store,plate,attempt,printer,op,state):
    epoch,enrollment = owner.execute("SELECT c.event_epoch,t.generation FROM production.control c CROSS JOIN "
        "production.endpoint_target_revision t WHERE t.kind='physical' AND t.target_id=%s",(printer,)).fetchone()
    with pg_store["service"].write.task("production_run_observe") as tx:
        return jobs.observe_attempt(tx,epoch=epoch,enrollment=enrollment,observation_id=uuid4(),attempt_id=attempt,
            printer_id=printer,generation=1,run="run-42",state=state,artifact_digest="1"*64,plate_id=plate,
            operation_id=op,occurred_at=datetime.now(timezone.utc),proof="correlated_run")


def test_mixed_order_revalidates_only_outstanding_sibling(pg_store,pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    uid,token = _session(owner,"jo-mixed")
    plate,attempt,printer,_,_,op = _paused_run(owner,pg_store,uid,accepted_sibling=True)
    assert _terminal_fact(owner,pg_store,plate,attempt,printer,op,"failed")["state"]=="failed"
    job,rev = owner.execute("SELECT j.job_id,j.revision FROM production.job j JOIN production.plate p USING(job_id) "
                            "WHERE p.plate_id=%s",(plate,)).fetchone()
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        result = jobs.change(tx,job,action="validate",revision=rev,reason="review failed unit")
    assert result["counts"]=={"accepted":1,"held":1}
    assert owner.execute("SELECT revision FROM production.plate WHERE job_id=%s AND ordinal=1",(job,)).fetchone()==(1,)
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s",(attempt,)).fetchone()==("failed",)


def test_downward_inspection_correction_retains_old_receipt(pg_store,pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    uid,token = _session(owner,"jo-down","administrator")
    plate,attempt,printer,_,_,op = _paused_run(owner,pg_store,uid,expected_quantity=3)
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    assert _terminal_fact(owner,pg_store,plate,attempt,printer,op,"completed")["state"]=="completed"
    revision = owner.execute("SELECT revision FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        original = jobs.inspect_attempt(tx,attempt,revision=revision,accepted=3,rejected=0,reason="counted")
    assert original["state"]=="accepted"
    first = original["inspection_id"]
    epoch,key = uuid4(),uuid4()
    context = owner.execute("INSERT INTO production.admission_context(origin_epoch,owner_id,project_key,operation,destination,"
        "submission_key,request_digest,normalization_version,issued_at,expires_at) VALUES(%s,%s,'','submit','hub',%s,%s,"
        "1,now()-interval '16 months',now()-interval '15 months 1 day') RETURNING context_id",(epoch,uid,key,'d'*64)).fetchone()[0]
    receipt = owner.execute("INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,"
        "origin_epoch,context_id,request_digest,job_id,original_outcome,recorded_at,retain_until) "
        "VALUES(%s,'','submit',%s,%s,%s,%s,%s,'held',now()-interval '16 months',now()-interval '2 months') RETURNING receipt_id",
        (uid,key,epoch,context,'d'*64,job)).fetchone()[0]
    with pg_store["service"].write.task("production_receipt_retention") as tx:
        assert jobs.retain_receipt(tx,receipt)["outcome"]=="archived"
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        corrected = jobs.inspect_attempt(tx,attempt,revision=original["revision"],accepted=2,rejected=1,reason="recount",correction_of=first)
    assert corrected["outcome"]=="ok"
    with pg_store["service"].write.task("production_receipt_retention") as tx:
        assert jobs.retain_receipt(tx,receipt,prune=True)["outcome"]=="held"
        assert jobs.retain_receipt(tx,None,prune=True)["outcome"]=="not_found"
    assert owner.execute("SELECT 1 FROM production.submission_archive WHERE receipt_id=%s",(receipt,)).fetchone()==(1,)


def _paused_run(owner,pg_store,uid,*,expected_quantity=1,accepted_sibling=False,prestart=False,initial_phase=None,cost_authority='spool'):
    plate,approval,q,printer = _plan(owner,uid)
    owner.execute("UPDATE production.plate SET expected_quantity=%s WHERE plate_id=%s",(expected_quantity,plate))
    attempt = uuid4()
    basis = {"authority":cost_authority,"spool":"7","marker":"birth","missing_reason":"not_reported","usage_input_id":"ch0",
             "rates":{k:{"missing_reason":"not_configured"} for k in ("tariff","labor","machine","overhead")}}
    with pg_store["service"].write.task("production_cost_capture") as tx:
        tx.cur.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",(attempt,plate,approval,q,Jsonb(basis)))
        assert tx.cur.fetchone() == (True,)
    # Start from a previously observed paused run and its durable, identified start operation; no device is contacted.
    phase = initial_phase or ("not_started" if prestart else "paused")
    assert phase in ("not_started", "staged", "running", "paused")
    before_start = phase in ("not_started", "staged")
    if phase != "not_started":
        owner.execute("UPDATE production.attempt SET state=%s,run_identity=%s WHERE attempt_id=%s",
                      (phase, None if before_start else "run-42", attempt))
    owner.execute("UPDATE production.plate SET state=%s WHERE plate_id=%s",("assigned" if before_start else "executing",plate))
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    if accepted_sibling:
        sibling = owner.execute("INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
            "SELECT job_id,artifact_id,owner_id,project_key,1,'draft' FROM production.plate WHERE plate_id=%s RETURNING plate_id",
            (plate,)).fetchone()[0]
        previous = uuid4()
        with pg_store["service"].write.task("production_cost_capture") as tx:
            tx.cur.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",(previous,sibling,approval,q,Jsonb(basis)))
            assert tx.cur.fetchone()==(True,)
        owner.execute("UPDATE production.attempt SET state='completed' WHERE attempt_id=%s",(previous,))
        owner.execute("UPDATE production.plate SET state='accepted' WHERE plate_id=%s",(sibling,))
        owner.execute("INSERT INTO production.run_inspection(attempt_id,plate_id,revision,actor,accepted,rejected,reason) "
                      "VALUES(%s,%s,1,%s,1,0,'historical signed count')",(previous,sibling,uid))
    artifact,reference = owner.execute("SELECT j.artifact_id,r.reference_id FROM production.job j "
        "JOIN production.artifact_reference r ON r.artifact_id=j.artifact_id WHERE j.job_id=%s",(job,)).fetchone()
    units = [{"plate_index":1,"copies":1,"expected_quantity":expected_quantity}]
    if accepted_sibling:
        units.append({"plate_index":2,"copies":1,"expected_quantity":1})
    payload = Jsonb({"schema_version":2,"artifact_id":str(artifact),"plates":units})
    owner.execute("UPDATE production.job SET request_payload=%s,request_digest=production.job_fingerprint(%s,'','hub'),"
                  "reference_id=%s,destination='hub' WHERE job_id=%s",(payload,payload,reference,job))
    claim = owner.execute("INSERT INTO production.execution_claim(attempt_id,printer_id,generation,lease_owner,"
                          "lease_until,state) VALUES(%s,%s,1,'adapter',now()+interval '1 hour','active') RETURNING claim_id",
                          (attempt,printer)).fetchone()[0]
    event = owner.execute("SELECT event_id FROM production.private_event WHERE source_key=%s",(str(attempt),)).fetchone()[0]
    op = uuid4()
    cmd = owner.execute("INSERT INTO production.command_intent(attempt_id,owner_id,project_key,actor_id,claim_id,"
                        "claim_generation,operation_key,action,state,event_id) VALUES(%s,%s,'',%s,%s,1,%s,'start',"
                        "%s,%s) RETURNING command_id",(attempt,uid,uid,claim,op,("claimed" if phase == "staged" else "pending") if before_start else "acknowledged",event)).fetchone()[0]
    owner.execute("INSERT INTO production.command_outbox(command_id,delivery_epoch,send_admitted_at) "
                  "VALUES(%s,%s,CASE WHEN %s THEN NULL ELSE now()-interval '1 minute' END)",(cmd,uuid4(),before_start))
    return plate,attempt,printer,claim,cmd,op


def test_safe_withdrawal_cancels_only_proven_unsent_attempt(pg_store,pg_role_conn):
    owner = pg_role_conn("sw_owner",autocommit=True)
    uid,token = _session(owner,"jo-withdraw")
    plate,attempt,_,claim,cmd,_ = _paused_run(owner,pg_store,uid,prestart=True)
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    def withdraw():
        with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
            return jobs.change(tx,job,action="hold",revision=1,reason="withdraw unfinished order")
    owner.execute("UPDATE production.command_outbox SET send_admitted_at=now() WHERE command_id=%s",(cmd,))
    assert withdraw()["outcome"]=="conflict"
    assert owner.execute("SELECT state FROM production.execution_claim WHERE claim_id=%s",(claim,)).fetchone()==("active",)
    assert owner.execute("SELECT count(*) FROM production.job_review WHERE job_id=%s",(job,)).fetchone()==(0,)
    # The positive case uses an untouched allocation. The previous ambiguous claim remains retained.
    plate,attempt,_,claim,cmd,_ = _paused_run(owner,pg_store,uid,prestart=True)
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    assert withdraw()["counts"]=={"held":1}
    assert owner.execute("SELECT production.attempt_phase(state,no_start_proven) FROM production.attempt WHERE attempt_id=%s",
                         (attempt,)).fetchone()==("not_started",)
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s",(cmd,)).fetchone()==("cancelled",)
    assert owner.execute("SELECT state FROM production.execution_claim WHERE claim_id=%s",(claim,)).fetchone()==("released",)


@pytest.mark.parametrize("outcome",["failed","cancelled","completed","uncertain"])
def test_revoked_actor_run_observation_and_terminal_evidence(pg_store,pg_role_conn,outcome,monkeypatch,tmp_path):
    owner = pg_role_conn("sw_owner",autocommit=True)
    uid,_ = _session(owner,"jo-run")
    plate,attempt,printer,claim,cmd,op = _paused_run(owner,pg_store,uid)
    owner.execute("UPDATE identity.app_user SET active=false WHERE id=%s",(uid,))
    epoch,enrollment = owner.execute("SELECT c.event_epoch,t.generation FROM production.control c CROSS JOIN "
        "production.endpoint_target_revision t WHERE t.kind='physical' AND t.target_id=%s",(printer,)).fetchone()
    observed = dict(epoch=epoch,enrollment=enrollment,observation_id=uuid4(),attempt_id=attempt,printer_id=printer,generation=1,run="run-42",
                    state=outcome,artifact_digest="1"*64,plate_id=plate,operation_id=op,
                    occurred_at=datetime.now(timezone.utc),proof="ambiguous" if outcome=="uncertain" else "correlated_run")
    def record(**overrides):
        with pg_store["service"].write.task("production_run_observe") as tx:
            return jobs.observe_attempt(tx,**{**observed,**overrides})
    assert record(state="not_started",proof="ambiguous")["outcome"] == "conflict"
    assert record(state="completed",proof="ambiguous")["outcome"] == "conflict"
    assert record(run="other-run")["outcome"] == "conflict"
    assert record(epoch=uuid4())["outcome"] == "conflict"
    if outcome=="failed":
        from spoolwarden.plugins.print_management.external_runs import ExternalRuns
        from spoolwarden.plugins.print_management.fleet import ManagedRunEvidence, Observation
        monkeypatch.setenv("FK_STATE",str(tmp_path/"state"))
        config.save({"modules":{"enterprise":True,"server":True,"print_management":True}})
        evidence = ManagedRunEvidence(observed["observation_id"],attempt,plate,op,"1"*64,"run-42","failed","correlated_run")
        timestamp = observed["occurred_at"].timestamp()
        sample = Observation("klipper",1,1,timestamp,timestamp,"online","failed",None,(),session="0"*32,managed_evidence=evidence)
        collector = ExternalRuns(SimpleNamespace(observe=lambda pid,generation:sample))
        collector.tick()
    else:
        assert record()["state"] == outcome
    assert record()["outcome"] == "existing"
    expected = "executing" if outcome=="uncertain" else "quality_review" if outcome=="completed" else "rework_required"
    assert owner.execute("SELECT state FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0] == expected
    assert owner.execute("SELECT state FROM production.execution_claim WHERE claim_id=%s",(claim,)).fetchone()[0] == (
        "uncertain" if outcome=="uncertain" else "released")
    if outcome!="uncertain":
        with pytest.raises(psycopg.errors.CheckViolation):
            owner.execute("UPDATE production.attempt SET state='running' WHERE attempt_id=%s",(attempt,))
