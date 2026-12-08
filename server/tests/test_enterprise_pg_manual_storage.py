"""Stage-two manual schema, AT-094 immutable costs, and fail-closed storage integration."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
from uuid import uuid4

import psycopg
import pytest

from spoolwarden import config, inventory_identity
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production_manual as manual
from spoolwarden.inventory_port import SpoolmanInventory
from test_print_management_ownership import _login
from test_print_management_admission_anchor import host  # disposable root-owned anchor fixture


def _plan(owner, uid, project=""):
    digest = "1"*64
    artifact = owner.execute("INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES(%s,%s,1,%s) "
                             "RETURNING artifact_id", (uid, project, digest)).fetchone()[0]
    job = owner.execute("INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,%s,%s) RETURNING job_id",
                        (uid, project, artifact)).fetchone()[0]
    plate = owner.execute("INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal) "
                          "VALUES(%s,%s,%s,%s,0) RETURNING plate_id", (job, artifact, uid, project)).fetchone()[0]
    ref = owner.execute("INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,"
                        "policy_revision,manifest_digest,quarantined) VALUES(%s,%s,%s,'p1','v1',%s,false) RETURNING reference_id",
                        (artifact,uid,project,digest)).fetchone()[0]
    approval = owner.execute("INSERT INTO production.artifact_approval(reference_id,artifact_id,owner_id,project_key,reviewer_id,"
                             "configuration_digest,configuration_revision,policy_revision,expires_at) "
                             "VALUES(%s,%s,%s,%s,%s,%s,1,'v1',now()+interval '1 hour') RETURNING approval_id",
                             (ref,artifact,uid,project,uid,digest)).fetchone()[0]
    printer = str(uuid4())
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,revision,"
                  "config_digest) VALUES(%s,%s,%s,1,1,%s)", (printer,uid,project,digest))
    qualification = owner.execute("INSERT INTO production.profile_qualification(printer_id,registration_generation,"
                                  "profile_revision,configuration_revision,configuration_digest,evidence_digest,reviewer_id) "
                                  "VALUES(%s,1,1,1,%s,%s,%s) RETURNING qualification_id", (printer,digest,digest,uid)).fetchone()[0]
    return plate,approval,qualification,printer


class _Inventory:
    inventory_backend_key = "spoolman"  # Preserve the released inventory generation/registration check.
    base_url = "http://disposable.invalid"  # Used only to select the local disposable authority generation.
    def __init__(self):
        self.row = {"id": 7, "registered": "original", "initial_weight": 1000, "price": 25}
    def get(self, path):
        assert path == "spool/7"
        return dict(self.row)


def test_managed_attempt_captures_first_basis_and_remains_private(pg_store, pg_role_conn, monkeypatch, tmp_path):
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "basis-owner", "operator")
        _, other = _login(cur, "basis-other", "operator")
    monkeypatch.setenv("FK_STATE", str(tmp_path/"state"))
    config.save({"modules": {"enterprise": True, "server": True, "print_management": True}})
    plate, approval, qualified, printer = _plan(owner, uid)
    client = _Inventory()
    provider = SpoolmanInventory(client)
    source = {"authority": inventory_identity.dataset_id("spoolman",client.base_url,False), "spool_id": 7,
              "marker": "original", "currency": "USD", "currency_revision": "material-prices/4",
              "usage_input_id": "material-channel-0"}
    def prepare(attempt):
        return manual.prepare_attempt(provider=provider, attempt=attempt, plate=plate,
                                      approval=approval, qualification=qualified, **source)
    def historical(tok, attempt):
        with pg_store["service"].read.user(hashlib.sha256(tok.encode()).digest(), consistency="fresh") as (tx, _):
            return manual.cost_basis(tx, attempt)
    # Independent actual service transactions race for the same plate. Only one unresolved attempt can survive.
    ids = [uuid4(), uuid4()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(prepare, ident) for ident in ids]
        results = [future.result(timeout=15) for future in futures]
    assert sorted(results) == [False,True]
    first = ids[results.index(True)]
    assert historical(other, first) is None
    basis = historical(token, first)
    assert (basis["source_price"],basis["source_unit"],basis["currency"],basis["price_per_g"]) == (
        25,"spool","USD",Decimal("0.025"))
    assert basis["source_revision"] and basis["registration_marker"] == "original"
    assert basis["rate_evidence"]["labor"] == {"missing_reason": "not_configured"}
    client.row["price"] = 80
    assert prepare(first)
    assert historical(token,first) == basis
    assert owner.execute("SELECT count(*) FROM production.private_event WHERE source='manual_prepare' AND source_key=%s",
                         (str(first),)).fetchone()[0] == 1
    assert owner.execute("SELECT count(*) FROM production.cost_basis_snapshot").fetchone()[0] == 1
    reader = pg_role_conn("sw_service_r", autocommit=True)
    assert reader.execute("SELECT ctx.production_drain_clear()").fetchone() == (False,)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE production.cost_basis_snapshot SET source_price=80 WHERE attempt_id=%s", (first,))
    owner.execute("UPDATE production.attempt SET state='completed' WHERE attempt_id=%s", (first,))
    assert reader.execute("SELECT ctx.production_drain_clear()").fetchone() == (True,)
    client.row["price"] = None
    second = uuid4()
    assert prepare(second)
    missing = historical(token,second)
    assert missing["price_per_g"] is None and missing["source_price"] is None and missing["missing_reason"] == "not_reported"
    client.row["price"] = 100
    assert historical(token,second) == missing
    assert historical(token,first) == basis
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        reader.execute("SELECT * FROM production.cost_basis_snapshot")


def test_circuit_verdict_includes_hidden_members_and_frozen_revision(pg_store, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, tok = _login(cur, "circuit-viewer", "operator")
        foreign, foreign_tok = _login(cur, "other-circuit-viewer", "operator")
    _,_,_,printer = _plan(owner,uid)
    _,_,_,other = _plan(owner,foreign)
    circuit = uuid4()
    def verdict(t, rev):
        with pg_store["service"].read.user(hashlib.sha256(t.encode()).digest(), consistency="fresh") as (tx,_):
            return manual.circuit_eligible(tx,printer,rev)
    for rev, budget, expected in ((1,90,False),(2,150,True),(3,None,False)):
        with owner.transaction():
            owner.execute("INSERT INTO production.circuit_profile VALUES(%s,%s,%s,10,true,%s,now())",
                          (circuit,rev,budget,uid))
            owner.execute("UPDATE production.circuit_binding SET active=false WHERE circuit_id=%s", (circuit,))
            for member,watts in ((printer,40),(other,60)):
                owner.execute("INSERT INTO production.circuit_binding VALUES(%s,%s,%s,%s,true,%s)",
                              (circuit,rev,member,member,watts))
            owner.execute("INSERT INTO production.circuit_guard VALUES(%s,%s) ON CONFLICT(circuit_id) "
                          "DO UPDATE SET revision=excluded.revision", (circuit,rev))
        assert verdict(tok,rev) is expected and not verdict(foreign_tok,rev)
        assert not verdict(tok,rev+1)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE production.circuit_binding SET max_input_w=1 WHERE circuit_id=%s", (circuit,))
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("INSERT INTO production.circuit_binding VALUES(%s,1,'late',NULL,false,1)", (circuit,))

def test_context_receipts_age_and_epoch_replay(host, pg_store, pg_role_conn):
    from spoolwarden.plugins.print_management import admission_anchor

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        epoch = admission_anchor.prepare(cur)
        uid,tok = _login(cur, "manual-submit", "operator")
        foreign_uid,foreign = _login(cur, "other-submit", "operator")
    owner.execute("UPDATE production.control SET admission_open=true WHERE singleton")
    payload = {"version": 1, "quantity": 3}
    key = uuid4()
    def call(token, fn, **overrides):
        params = dict(project="",destination="hub",key=key,canonical_payload=payload)
        params.update(overrides)
        with pg_store["service"].write.user(hashlib.sha256(token.encode()).digest()) as (tx,_):
            return fn(tx,**params)
    context = call(tok,manual.issue_context)
    assert context is not None
    status = lambda token, **kw: call(token, manual.submission_status, context=context, **kw)
    assert status(tok)[0] == "eligible"
    assert status(foreign)[0] == "reconciliation_required"
    assert status(tok, destination="other")[0] == "reconciliation_required"
    _,_,_,printer = _plan(owner,uid,"team")
    owner.execute("UPDATE production.printer_profile SET pool_id='team-pool' WHERE printer_id=%s",(printer,))
    for destination in (printer,"team-pool"):
        scoped = dict(project="team",destination=destination,key=uuid4())
        scoped_context = call(tok,manual.issue_context,**scoped)
        assert scoped_context is not None
        def scoped_status():
            return call(tok,manual.submission_status,context=scoped_context,**scoped)[0]
        assert scoped_status() == "eligible"
        owner.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id=%s",(foreign_uid,printer))
        assert scoped_status() == "reconciliation_required"
        owner.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id=%s",(uid,printer))
        assert scoped_status() == "reconciliation_required"
    plate,_,_,_ = _plan(owner,uid)
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0]
    receipt = owner.execute("INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,"
                            "origin_epoch,context_id,request_digest,job_id,original_outcome,recorded_at,retain_until) "
                            "SELECT owner_id,project_key,operation,submission_key,origin_epoch,context_id,request_digest,"
                            "%s,'held',now(),now()+interval '13 months' FROM production.admission_context WHERE context_id=%s "
                            "RETURNING receipt_id", (job,context)).fetchone()[0]
    owner.execute("INSERT INTO production.receipt_tombstone(receipt_id,owner_id,project_key,recovery_state) "
                  "VALUES(%s,%s,'','reconciliation_required')", (receipt,uid))
    with owner.transaction(), owner.cursor() as cur:
        assert admission_anchor.prepare(cur,recover=True) != epoch
    assert status(tok) == ("existing",receipt,job,"reconciliation_required")
    assert status(tok,canonical_payload={"quantity": 4})[0] == "conflict"
    assert status(foreign)[1:] == (None,None,None)
    assert call(tok,manual.issue_context,key=uuid4()) is None
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("DELETE FROM production.idempotency_receipt WHERE receipt_id=%s", (receipt,))
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("INSERT INTO production.admission_context(origin_epoch,owner_id,project_key,operation,destination,"
                      "submission_key,request_digest,normalization_version,issued_at,expires_at) "
                      "VALUES(%s,%s,'','submit','hub',%s,%s,1,now(),now()+interval '31 days')",
                      (epoch,uid,uuid4(),"0"*64))


def test_manual_history_and_circuit_survive_guarded_restore(pg_cluster,pg_db,pg_role_conn,tmp_path):
    from psycopg.types.json import Jsonb
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy, _seed_user

    uid = "usr_manualarchive"
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner,uid,"manual-archive")
    plate,approval,qualified,printer = _plan(owner,uid)
    circuit = uuid4()
    owner.execute("INSERT INTO production.circuit_profile VALUES(%s,1,100,5,true,%s,now())",(circuit,uid))
    owner.execute("INSERT INTO production.circuit_binding VALUES(%s,1,'m',%s,true,60)",(circuit,printer))
    owner.execute("INSERT INTO production.circuit_guard VALUES(%s,1)",(circuit,))
    owner.commit()
    _release(owner)
    attempt = uuid4()
    basis = {"authority":"store-A","spool":"7","marker":"registered-7","source_revision":"authority-1",
             "effective_at":"2026-01-01T00:00:00Z","price":"18","unit":"kg","priced_grams":"1000",
             "currency":"USD","currency_revision":"config-1","usage_input_id":"fixture-usage",
             "rates":{k:{"missing_reason":"not_configured"} for k in ("tariff","labor","machine","overhead")}}
    writer = pg_role_conn("sw_service_w")
    writer.execute("SELECT ctx.begin_task('production_ingest')")
    assert writer.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",
                          (attempt,plate,approval,qualified,Jsonb(basis))).fetchone() == (False,)
    writer.execute("SELECT ctx.begin_task('production_cost_capture')")
    assert writer.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",
                          (attempt,plate,approval,qualified,Jsonb(basis))).fetchone() == (True,)
    writer.commit()
    _release(writer)
    owner = pg_role_conn("sw_owner",autocommit=True)
    def usage(revision, correction=None, key="source-7", reason=None):
        return owner.execute(
            "INSERT INTO production.usage_input(attempt_id,owner_id,project_key,authority_id,source_key,source_revision,"
            "observed_at,recorded_at,consumed_g,correction_of,reviewer_id,reason,provisional_until,retain_until) "
            "VALUES(%s,%s,'','store-A',%s,%s,'2025-01-01 UTC',now(),12,%s,%s,%s,'2025-01-08 UTC',"
            "now()+interval '13 months') RETURNING usage_id",(attempt,uid,key,revision,correction,uid,reason)).fetchone()[0]
    original = usage("rev1")
    with pytest.raises(psycopg.errors.UniqueViolation):
        usage("unreviewed-replay")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        usage("rev2",original,"other-source","review")
    with pytest.raises(psycopg.errors.CheckViolation):
        usage("rev2",original,reason=" ")
    corrected = usage("rev2",original,reason="weighed spool")
    _release(owner)
    dump = tmp_path/"manual.dump"
    _dump(pg_role_conn,dump)
    result = _run(pg_cluster,pg_db,tmp_path,dump,"restore-manual-history")
    assert result.ok
    owner = pg_role_conn("sw_owner",autocommit=True)
    assert owner.execute("SELECT c.price_per_g,c.currency,c.currency_revision,c.source_revision,a.configuration_digest "
                         "FROM production.cost_basis_snapshot c JOIN production.attempt a USING(attempt_id) WHERE attempt_id=%s",
                         (attempt,)).fetchone() == (Decimal("0.018"),"USD","config-1","authority-1","1"*64)
    assert owner.execute("SELECT count(*) FROM production.private_event WHERE source='manual_prepare' "
                         "AND source_key=%s",(str(attempt),)).fetchone() == (1,)
    assert owner.execute("SELECT correction_of,reason FROM production.usage_input WHERE usage_id=%s",
                         (corrected,)).fetchone() == (original,"weighed spool")
    assert owner.execute("SELECT admission_open,recovery_hold FROM production.control").fetchone() == (False,True)
