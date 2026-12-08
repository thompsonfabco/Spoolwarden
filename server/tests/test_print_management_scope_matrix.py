"""AT-026 mounted production projections and unavailable capability routes."""
import hashlib
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from test_print_management_admission_anchor import host
from test_print_management_ownership import _login


def _seed_resource(db, uid, project, name, blobs):
    content = ("Private production payload: " + name).encode()
    digest = hashlib.sha256(content).hexdigest()
    (blobs / digest).write_bytes(content)
    artifact = db.execute("INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) "
                          "VALUES(%s,%s,%s,%s) RETURNING artifact_id", (uid,project,len(content),digest)).fetchone()[0]
    job = db.execute("INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,%s,%s) RETURNING job_id",
                     (uid,project,artifact)).fetchone()[0]
    printer = "printer-" + name
    db.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,registry_generation,"
               "revision,config_digest) VALUES(%s,%s,%s,%s,1,1,%s)", (printer,uid,project,"pool-"+name,digest))
    event = db.execute("INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,"
                       "source,source_key,payload) VALUES('job.held',%s,%s,%s,%s,now(),'scope-test',%s,'{}') "
                       "RETURNING event_id", (uid,project,"pool-"+name,printer,name)).fetchone()[0]
    endpoint = db.execute("INSERT INTO production.endpoint_binding(printer_id,owner_id,revision,enabled) "
                          "VALUES(%s,%s,1,false) RETURNING endpoint_id", (printer,uid)).fetchone()[0]
    db.execute("INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,physical_binding_id,"
               "binding_digest,revision,enabled) VALUES(%s,%s,%s,%s,'physical',%s,%s,1,false)",
               (endpoint,uid,"gateway-"+name,"Station "+name,endpoint,digest))
    return dict(artifact=str(artifact), job=str(job), event=str(event), printer=printer,
                endpoint=str(endpoint), content=content)


@pytest.fixture
def scoped(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        left_id, left = _login(cur, "dept-one-admin", "administrator")
        right_id, right = _login(cur, "dept-two-admin", "administrator")
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({"modules":{"server":True,"enterprise":True,"print_management":True},
                 "print_management":{"profile":"manual_core"}})
    blobs = config.paths().state / "production" / "artifacts"
    # Seed the pre-existing blob tree with the permissions normal intake gives both directories.
    blobs.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    blobs.mkdir(exist_ok=True, mode=0o700)
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true) ON CONFLICT DO NOTHING")
    for dept in ("one","two"):
        db.execute("INSERT INTO production.scope_domain(department_key,site_key,project_scope) VALUES(%s,%s,%s)",
                   ("dept-"+dept,"site-"+dept,"scope-"+dept))
    entries = {}
    for uid, dept, name in ((left_id,"one","one"),(right_id,"two","two"),(left_id,"two","former")):
        project = "project-" + name
        db.execute("INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                   "VALUES(%s,%s,%s,%s,%s)", (uid,project,"dept-"+dept,"site-"+dept,"scope-"+dept))
        db.execute("INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) VALUES(%s,%s,%s,%s)",
                   (uid,project,"pool-"+name,"pool-scope-"+name))
        entries[name] = _seed_resource(db,uid,project,name,blobs)
    for uid,dept,pools in ((left_id,"one",["one"]),(right_id,"two",["two","former"])):
        for pool in ["", *["pool-scope-"+name for name in pools]]:
            db.execute("INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
                       "VALUES(%s,%s,%s,%s,%s)", (uid,"dept-"+dept,"site-"+dept,"scope-"+dept,pool))
    with TestClient(create_app(sm=object(), printers=object())) as client:
        def call(token, method, path, **kwargs):
            headers = {**kwargs.pop("headers", {}), "Authorization": "Bearer " + token}
            return client.request(method, "/api/production/v1/" + path, headers=headers, **kwargs)
        yield db, call, left, right, left_id, entries


def test_department_scope_filters_ids_lists_blobs_events_and_endpoints(scoped):
    db, call, left, right, left_id, rows = scoped
    allowed = rows["one"]
    gateway = "gateway/endpoints"
    # Renew the restored endpoint through its normal review flow before testing membership withdrawal.
    for token, row in ((left,allowed),(right,rows["two"])):
        review = call(token,"POST",gateway,json={"review":True,"printer_id":row["printer"]})
        assert review.status_code == 200, review.text
        approved = call(token,"PATCH",gateway+"/"+row["endpoint"],json={"revision":1,
                        "printer_id":row["printer"],"binding_digest":review.json()["binding_digest"]})
        assert approved.status_code == 200, approved.text
        assert call(token,"GET",gateway+"/"+row["endpoint"]+"/status").status_code == 200
        assert call(token,"HEAD",gateway+"/"+row["endpoint"]+"/events").status_code == 200
    jobs = call(left, "GET", "jobs").json()
    assert (jobs["count"], [j["id"] for j in jobs["jobs"]]) == (1, [allowed["job"]])
    fleet = call(left, "GET", "fleet").json()["printers"]
    assert [p["id"] for p in fleet] == [allowed["printer"]]
    endpoints = call(left, "GET", "gateway/endpoints").json()["endpoints"]
    assert [e["id"] for e in endpoints] == [allowed["endpoint"]]
    assert {e["id"] for e in call(left, "GET", "events").json()["events"]} == {allowed["event"]}
    assert call(left, "GET", "artifacts/"+allowed["artifact"]+"/download").content == allowed["content"]
    assert call(right, "GET", "artifacts/"+rows["two"]["artifact"]+"/download").content == rows["two"]["content"]
    for hidden in (rows["two"], rows["former"]):
        for template, field in (("jobs/{}", "job"), ("artifacts/{}", "artifact"), ("artifacts/{}/download", "artifact"),
                                ("fleet/{}", "printer"), ("gateway/endpoints/{}/status", "endpoint")):
            denied = call(left, "GET", template.format(hidden[field]))
            missing = call(left, "GET", template.format(uuid4()))
            assert denied.status_code == missing.status_code == 404, (template,denied.text)
            assert denied.json() == missing.json()
        endpoint = "gateway/endpoints/" + hidden["endpoint"]
        assert call(left, "HEAD", endpoint+"/events").status_code == 404
        assert call(left, "POST", "jobs/"+hidden["job"]+"/hold", json={"revision":1,"reason":"fixture"}).status_code == 404
    assert db.execute("SELECT count(*) FROM production.artifact_access WHERE actor_id=%s", (left_id,)).fetchone() == (1,)
    # Keep project membership while removing the narrower pool. Immediately reauthorize pool resources.
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope=%s", (left_id,"pool-scope-one"))
    assert call(left, "GET", "fleet/"+allowed["printer"]).status_code == 404
    assert call(left, "GET", "gateway/endpoints").json()["endpoints"] == []
    assert call(left, "GET", gateway+"/"+allowed["endpoint"]+"/status").status_code == 404
    assert call(left, "HEAD", gateway+"/"+allowed["endpoint"]+"/events").status_code == 404
    assert call(left, "GET", "artifacts/"+allowed["artifact"]+"/download").content == allowed["content"]
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s", (left_id,))
    assert call(left, "GET", "jobs").json()["count"] == 0
    assert call(left, "GET", "artifacts/"+allowed["artifact"]+"/download").status_code == 404


def test_unselected_routes_remain_absent_for_scoped_administrator(scoped):
    db, call, left, _, _, rows = scoped
    eid = rows["one"]["endpoint"]
    # Historical enabled metadata does not install an unselected gateway submission/control/camera route.
    db.execute("UPDATE production.endpoint_binding SET enabled=true WHERE endpoint_id=%s", (eid,))
    db.execute("UPDATE production.gateway_endpoint SET enabled=true WHERE endpoint_id=%s", (eid,))
    # Every route for unselected stage 3–6 capabilities in the handoff routes.csv.
    routes = (("GET","plates/{}/candidates"), ("GET","rules"), ("POST","rules"),
              ("POST","rules/{}/simulate"), ("POST","rules/{}/publish"), ("POST","automation/arm"),
              ("POST","automation/disarm"), ("GET","meters"), ("POST","meters"), ("GET","telemetry"),
              ("GET","reports"), ("POST","exports"), ("POST","gateway/endpoints/{}/submit"),
              ("POST","gateway/endpoints/{}/commands"), ("GET","gateway/endpoints/{}/camera"),
              ("GET","gateway/qualification"))
    for method, template in routes:
        reply = call(left, method, template.format(eid))
        assert (reply.status_code, reply.json()["error"]) == (404,"not_found"), (method,template,reply.text)


def test_scoped_upload_and_job_writes_recheck_membership(scoped, host, pg_store, monkeypatch):
    from spoolwarden import cli
    from spoolwarden.cli import context
    from test_print_management_uploads import declaration

    db, call, left, _, left_id, rows = scoped
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0
    data = b"; registered scoped reference\n"
    def create(name):
        return call(left, "POST", "uploads", json={**declaration(data), "project": "project-"+name})

    hidden = create("former")
    missing = create("missing")
    assert hidden.status_code == missing.status_code == 403, (hidden.text, missing.text)
    assert hidden.json() == missing.json()
    reservation = create("one")
    assert reservation.status_code == 201, reservation.text
    upload = "uploads/" + reservation.json()["upload_id"]
    ready = create("one")
    assert ready.status_code == 201, ready.text
    ready_path = "uploads/" + ready.json()["upload_id"]
    assert call(left,"PUT",ready_path+"/chunks",content=data,headers={"Upload-Offset":"0"}).status_code == 200
    finalized = call(left,"POST",ready_path+"/finalize")
    assert finalized.status_code == 200, finalized.text
    artifact_count = db.execute("SELECT count(*) FROM production.artifact").fetchone()
    order = {"schema_version":2, "artifact_id":finalized.json()["artifact_id"], "plates":[{"plate_index":1,"copies":1}],
             "project_id":"project-one", "printer_id":rows["one"]["printer"]}
    issued = call(left, "POST", "admission-contexts", json=order)
    assert issued.status_code in (200,201), issued.text
    first = call(left,"POST","admission-contexts",json=order)
    assert first.status_code in (200,201), first.text
    transport = ("idempotency_key","admission_context_id","admission_epoch")
    admitted = call(left,"POST","jobs",json={**order, **{k:first.json()[k] for k in transport}})
    assert admitted.status_code == 201, admitted.text
    resource = "jobs/" + admitted.json()["job_id"]
    assert db.execute("SELECT parser_manifest->>'disposition',quarantined FROM production.artifact_reference "
                      "WHERE artifact_id=%s", (order["artifact_id"],)).fetchall() == [("validated", False)]
    assert db.execute("SELECT count(*) FROM production.profile_qualification WHERE printer_id=%s",
                      (order["printer_id"],)).fetchone() == (0,)
    # The scoped user can create and read demand for this enrolled, unqualified printer.
    detail = call(left, "GET", resource)
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == admitted.json()["job_id"]
    assert detail.json()["counts"] == {"held": 1}
    # These events come from the real job and plate producers, which do not copy the destination pool.
    original = {**order, **{k:first.json()[k] for k in transport}}
    event_ids = {str(x[0]) for x in db.execute("SELECT event_id FROM production.private_event WHERE "
        "(source='job_admission' AND payload->>'job_id'=%s) OR (source='job_plate' AND payload->>'plate_id' IN "
        "(SELECT plate_id::text FROM production.plate WHERE job_id=%s))",(admitted.json()["job_id"],admitted.json()["job_id"])).fetchall()}
    assert event_ids and event_ids <= {event["id"] for event in call(left,"GET","events").json()["events"]}
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='pool-scope-one'",(left_id,))
    assert not event_ids.intersection(event["id"] for event in call(left,"GET","events").json()["events"])
    replay = call(left,"POST","jobs",json=original)
    assert replay.status_code in (403,404), replay.text
    assert admitted.json()["job_id"] not in replay.text and admitted.json()["receipt_id"] not in replay.text
    # A tombstone retains the original scope. Both replay and reconciliation stay closed while its pool is revoked.
    db.execute("INSERT INTO production.receipt_tombstone(receipt_id,owner_id,project_key,recovery_state) "
               "VALUES(%s,%s,'project-one','reconciliation_required')",(admitted.json()["receipt_id"],left_id))
    assert call(left,"POST","jobs",json=original).status_code in (403,404)
    assert call(left,"GET","submission-reconciliation?project=project-one").json().get("items") == []
    # Project membership is intact; restore just the reviewed pool membership for the project-level checks below.
    db.execute("INSERT INTO production.scope_membership VALUES(%s,'dept-one','site-one','scope-one','pool-scope-one')",(left_id,))
    from spoolwarden.enterprise.store.repos import production_jobs as jobs
    archive_context = call(left,"POST","admission-contexts",json=order)
    assert archive_context.status_code in (200,201), archive_context.text
    archive_order = {**order, **{k:archive_context.json()[k] for k in transport}}
    archived = call(left,"POST","jobs",json=archive_order)
    assert archived.status_code == 201, archived.text
    archived_job, archived_receipt = archived.json()["job_id"], archived.json()["receipt_id"]
    import hashlib
    with pg_store["service"].write.user(hashlib.sha256(left.encode()).digest(),expected_user_id=left_id) as (tx,_):
        cancelled = jobs.change(tx,archived_job,action="cancel",revision=1,reason="scoped retention fixture")
        assert cancelled["counts"] == {"cancelled":1}, cancelled
    with pg_store["service"].write.task("production_receipt_retention") as tx:
        assert jobs.retain_receipt(tx,archived_receipt)["outcome"] == "archived"
    assert db.execute("SELECT job_id::text FROM production.submission_archive WHERE receipt_id=%s",
                      (archived_receipt,)).fetchone() == (archived_job,)
    allowed_replay = call(left,"POST","jobs",json=archive_order)
    assert allowed_replay.status_code == 200 and allowed_replay.json()["job_id"] == archived_job
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='pool-scope-one'",(left_id,))
    denied_replay = call(left,"POST","jobs",json=archive_order)
    assert denied_replay.status_code in (403,404), denied_replay.text
    assert archived_job not in denied_replay.text and archived_receipt not in denied_replay.text
    order.update({k:issued.json()[k] for k in transport})
    job_count = db.execute("SELECT count(*) FROM production.job").fetchone()
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s", (left_id,))
    assert call(left, "PUT", upload+"/chunks", content=data, headers={"Upload-Offset":"0"}).status_code == 404
    assert call(left, "POST", upload+"/finalize").status_code == 404
    denied = call(left, "POST", "jobs", json=order)
    assert denied.status_code in (403,404,409), denied.text
    assert call(left,"GET",resource).status_code == 404
    for action in ("validate","approve","hold","release"):
        decision = call(left,"POST",resource+"/"+action,json={"revision":1,"reason":"stale scope"})
        assert decision.status_code == 404, (action,decision.text)
    assert db.execute("SELECT state FROM production.plate WHERE job_id=%s",
                      (admitted.json()["job_id"],)).fetchall() == [("held",)]
    assert db.execute("SELECT count(*) FROM production.job").fetchone() == job_count
    assert db.execute("SELECT count(*) FROM production.artifact").fetchone() == artifact_count
    assert call(left, "GET", "submission-reconciliation?project=project-one").json().get("items") == []
    patch = call(left, "PATCH", "gateway/endpoints/"+rows["one"]["endpoint"],
                 json={"revision":1, "display_name":"denied change"})
    assert patch.status_code in (403,404), patch.text
    assert db.execute("SELECT display_name FROM production.gateway_endpoint WHERE endpoint_id=%s",
                      (rows["one"]["endpoint"],)).fetchone() == ("Station one",)

def test_disabled_scope_deployment_cannot_reopen_private_resources(scoped):
    db, call, left, _, _, rows = scoped
    known = rows["one"]
    blob = "artifacts/" + known["artifact"] + "/download"
    assert call(left, "GET", blob).content == known["content"]
    db.execute("UPDATE production.scope_deployment SET enabled=false WHERE singleton")
    assert call(left, "GET", "jobs").json()["count"] == 0
    assert call(left, "GET", "fleet").json()["printers"] == []
    assert call(left, "GET", "events").json()["events"] == []
    assert call(left, "GET", "gateway/endpoints").json()["endpoints"] == []
    assert call(left, "GET", blob).status_code == 404
