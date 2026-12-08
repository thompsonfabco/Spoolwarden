"""AT-026 explicit scope intersections apply before counts, joins, identifiers and definer writes."""
import hashlib
from uuid import uuid4

import psycopg
import pytest

from spoolwarden.enterprise import policy
from test_print_management_ownership import _login


def test_scope_intersections_and_cursor_revocation(pg_role_conn, pg_store):
    owner = pg_role_conn("sw_owner", autocommit=True)
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    with owner.transaction(), owner.cursor() as cur:
        user, token = _login(cur, "scope-test-owner", "operator")
        manager, privileged = _login(cur, "scope-test-manager", "administrator")
        other, outsider = _login(cur, "scope-test-other", "operator")
    docs = {}
    events = {}
    for department in ("metal","wood"):
        owner.execute("INSERT INTO production.scope_domain VALUES(%s,'north','project')", (department,))
        owner.execute("INSERT INTO production.scope_project_map VALUES(%s,%s,%s,'north','project')",
                      (user,department,department))
        owner.execute("INSERT INTO production.scope_pool_map VALUES(%s,%s,%s,'floor')", (user,department,department))
        ident = owner.execute("INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) "
            "VALUES(%s,%s,1,%s) RETURNING artifact_id", (user,department,"a"*64)).fetchone()[0]
        docs[department] = ident
        owner.execute("INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,%s,%s)",
                      (user,department,ident))
        owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,"
            "registry_generation,revision,config_digest) VALUES(%s,%s,%s,%s,1,1,%s)",
            (department,user,department,department,"b"*64))
        events[department] = owner.execute("INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,"
            "printer_id,occurred_at,source,source_key,payload) VALUES('policy.changed',%s,%s,%s,%s,now(),"
            "'scope-fixture',%s,'{}') RETURNING event_id",(user,department,department,department,str(uuid4()))).fetchone()[0]
    for actor in (user,manager):
        for pool_scope in ("","floor"):
            owner.execute("INSERT INTO production.scope_membership VALUES(%s,'metal','north','project',%s)",(actor,pool_scope))
    # A pool designation alone never authorizes a project.
    owner.execute("INSERT INTO production.scope_membership VALUES(%s,'wood','north','project','floor')",(other,))
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")

    def read(raw, sql, args=()):
        with pg_store["service"].read.user(hashlib.sha256(raw.encode()).digest(), consistency="fresh") as (tx,_):
            tx.cur.execute(sql,args)
            return tx.cur.fetchall()

    for reader in (token,privileged):
        assert read(reader,"SELECT count(*) FROM v_self.production_job j JOIN v_self.production_artifact a "
            "ON a.artifact_id=j.artifact_id WHERE j.owner_id=%s",(user,)) == [(1,)]
        assert read(reader,"SELECT artifact_id FROM v_self.production_artifact WHERE artifact_id=%s",(docs["wood"],)) == []
        assert read(reader,"SELECT event_id FROM v_self.production_event WHERE event_id IN (%s,%s)",
                    tuple(events.values())) == [(events["metal"],)]
    assert read(outsider,"SELECT count(*) FROM v_self.production_artifact WHERE artifact_id IN (%s,%s)",
                tuple(docs.values())) == [(0,)]
    # Direct invocation has exactly the row and column contract of the published allowed view.
    for reader in (token,privileged,outsider):
        assert read(reader, "SELECT * FROM v_self.read_production_artifact() ORDER BY artifact_id") == read(
            reader, "SELECT * FROM v_self.production_artifact ORDER BY artifact_id")
    assert read(token,"SELECT ctx.production_may_download(%s)",(docs["wood"],)) == [(False,)]
    # A complete-pool check includes hidden and as-yet-unmapped enrolled printers.
    owner.execute("INSERT INTO production.scope_pool_map VALUES(%s,'metal','shared-pool','floor')",(user,))
    owner.execute("UPDATE production.printer_profile SET pool_id='shared-pool' WHERE printer_id='metal'")
    pool_job = owner.execute("INSERT INTO production.job(owner_id,project_key,artifact_id,destination) "
        "VALUES(%s,'metal',%s,'shared-pool') RETURNING job_id",(user,docs["metal"])).fetchone()[0]
    assert read(token,"SELECT job_id FROM v_self.production_job WHERE job_id=%s",(pool_job,)) == [(pool_job,)]
    owner.execute("UPDATE production.printer_profile SET pool_id='shared-pool' WHERE printer_id='wood'")
    assert read(token,"SELECT job_id FROM v_self.production_job WHERE job_id=%s",(pool_job,)) == []
    # Hidden uploads still count toward the owner's aggregate capacity. No private count is returned.
    for number in range(4):
        owner.execute("INSERT INTO production.upload_session(owner_id,project_key,filename,digest,byte_length) "
            "VALUES(%s,'wood','private.gcode',%s,1)",(user,str(number)*64))
    with pg_store["service"].write.user(hashlib.sha256(token.encode()).digest()) as (tx,_):
        tx.cur.execute("SELECT * FROM api.production_upload_create(1,%s,'visible.gcode','metal',100000000)",
                       ("a"*64,))
        assert tx.cur.fetchone() == ("quota",None)
    old_tag = read(token,"SELECT ctx.production_page_tag(0)")[0][0]
    assert old_tag
    owner.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='floor'",(user,))
    assert read(token,"SELECT event_id FROM v_self.production_event WHERE event_id=%s",(events["metal"],)) == []
    assert read(token,"SELECT ctx.production_page_tag(0)")[0][0] != old_tag
    assert read(token,"SELECT ctx.production_may_download(%s)",(docs["metal"],)) == [(True,)]
    owner.execute("UPDATE production.scope_deployment SET enabled=false")
    assert read(token,"SELECT count(*) FROM v_self.production_artifact WHERE artifact_id IN (%s,%s)",
                tuple(docs.values())) == [(0,)]
    for role in ("sw_web_r","sw_service_r","sw_service_w"):
        restricted = pg_role_conn(role,autocommit=True)
        for signature in ("ctx.production_scope_related(text,uuid)","api.production_job_complete(uuid,text,text)",
                          "api.production_pool_complete(text,text,text)","api.production_upload_capacity(text,text,bigint,bigint)"):
            oid = owner.execute("SELECT %s::regprocedure::oid",(signature,)).fetchone()[0]
            assert restricted.execute("SELECT has_function_privilege(current_user,%s::oid,'execute')",(oid,)).fetchone() == (False,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            restricted.execute("SELECT api.production_job_complete(%s,%s,NULL)",(uuid4(),user))
    unrestricted = pg_role_conn("sw_service_w",autocommit=True)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        unrestricted.execute("INSERT INTO production.scope_membership VALUES(%s,'wood','north','project','')",(user,))



def test_hidden_allocated_attempt_cannot_appear_settled(pg_role_conn, pg_store):
    from spoolwarden.enterprise.store.repos import production_jobs as jobs
    from test_enterprise_pg_job_lifecycle import _paused_run, _session

    owner = pg_role_conn("sw_owner",autocommit=True)
    uid, token = _session(owner,"scope-held-work","administrator")
    plate, attempt, printer, claim, command, _ = _paused_run(owner,pg_store,uid,prestart=True)
    job = owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s",(plate,)).fetchone()[0]
    assert owner.execute("SELECT destination FROM production.job WHERE job_id=%s",(job,)).fetchone() == ("hub",)
    owner.execute("UPDATE production.printer_profile SET pool_id='shared' WHERE printer_id=%s",(printer,))
    owner.execute("INSERT INTO production.scope_domain VALUES('lab','site','project')")
    owner.execute("INSERT INTO production.scope_project_map VALUES(%s,'','lab','site','project')",(uid,))
    owner.execute("INSERT INTO production.scope_pool_map VALUES(%s,'','shared','physical')",(uid,))
    owner.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','project',''),(%s,'lab','site','project','physical')",(uid,uid))
    # An ordinary visible source printer may report usage on a job whose assigned printer later leaves scope.
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,config_digest) "
                  "VALUES('still-visible',%s,1,1,%s)",(uid,"c"*64))
    usage = owner.execute("INSERT INTO production.private_event(kind,owner_id,printer_id,occurred_at,source,source_key,payload) "
        "VALUES('usage.linked',%s,'still-visible',now(),'managed_usage',%s,jsonb_build_object('attempt_id',%s::uuid)) "
        "RETURNING event_id",(uid,str(uuid4()),attempt)).fetchone()[0]
    # Populate historical and tracked contexts over the same hub destination. The live HTTP case checks issuance.
    historical,unused,submitted = uuid4(),uuid4(),uuid4()
    for ident in (historical,unused,submitted):
        owner.execute("INSERT INTO production.admission_context(context_id,origin_epoch,owner_id,project_key,operation,"
                      "destination,submission_key,request_digest,normalization_version,expires_at) "
                      "VALUES(%s,gen_random_uuid(),%s,'','submit','hub',%s,%s,1,now()+interval '1 day')",
                      (ident,uid,ident,"a"*64))
    for ident in (unused,submitted):
        owner.execute("INSERT INTO production.scope_context_resolution(context_id,owner_id,project_key,submission_key) "
                      "VALUES(%s,%s,'',%s)",(ident,uid,ident))
    owner.execute("INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,origin_epoch,"
        "context_id,request_digest,job_id,original_outcome,recorded_at,retain_until) SELECT owner_id,project_key,"
        "operation,submission_key,origin_epoch,context_id,request_digest,%s,'held',now(),now()+interval '14 months' "
        "FROM production.admission_context WHERE context_id=%s",(job,submitted))
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    with pg_store["service"].read.user(token,consistency="fresh") as (tx,_):
        tx.cur.execute("SELECT job_id FROM v_self.production_job WHERE job_id=%s",(job,))
        assert tx.cur.fetchone() == (job,)
        assert jobs.reconciliation(tx,key=unused)["items"][0]["job_id"] is None
        assert jobs.reconciliation(tx,key=submitted)["items"][0]["job_id"] == str(job)
        assert jobs.reconciliation(tx,key=historical)["items"] == []
        tx.cur.execute("SELECT event_id FROM v_self.production_event WHERE event_id=%s",(usage,))
        assert tx.cur.fetchone() == (usage,)
    owner.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='physical'",(uid,))
    with pg_store["service"].read.user(token,consistency="fresh") as (tx,_):
        assert jobs.reconciliation(tx,key=unused)["items"][0]["job_id"] is None
        assert jobs.reconciliation(tx,key=submitted)["items"] == []
        tx.cur.execute("SELECT event_id FROM v_self.production_event WHERE event_id=%s",(usage,))
        assert tx.cur.fetchone() is None
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        assert jobs.reconcile(tx,submitted,reason="unresolved",evidence="fixture")["outcome"] == "not_found"
    assert owner.execute("SELECT count(*) FROM production.submission_review WHERE context_id=%s",(submitted,)).fetchone() == (0,)
    with pg_store["service"].write.user(token,expected_user_id=uid) as (tx,_):
        result = jobs.change(tx,job,action="hold",revision=1,reason="scope lost")
        assert result["outcome"] in ("not_found","denied")
    assert owner.execute("SELECT state FROM production.command_intent WHERE command_id=%s",(command,)).fetchone() == ("pending",)
    assert owner.execute("SELECT state FROM production.attempt WHERE attempt_id=%s",(attempt,)).fetchone() == ("not_started",)
    assert owner.execute("SELECT state FROM production.execution_claim WHERE claim_id=%s",(claim,)).fetchone() == ("active",)
