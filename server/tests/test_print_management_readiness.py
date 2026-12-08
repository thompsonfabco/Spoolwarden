from datetime import datetime, timezone
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store.repos import production_runs
from spoolwarden.plugins.print_management.fleet import Observation, PhysicalSnapshot
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_ownership import _login
from test_print_management_uploads import uploads


@pytest.fixture
def station(uploads, pg_store):
    call, db, _, foreign, viewer = uploads
    with db.transaction(), db.cursor() as cur:
        uid, operator = _login(cur, "ready-operator", "administrator")
    epoch = uuid4()
    db.execute("UPDATE production.control SET recovery_hold=false,admission_open=true,admission_epoch=%s", (epoch,))
    plate, attempt, printer, _, command, _ = _paused_run(db, pg_store, uid, initial_phase="staged")
    db.execute("UPDATE production.command_outbox SET delivery_epoch=%s,lease_owner='adapter',lease_until=now()+interval '1 hour' "
               "WHERE command_id=%s", (epoch, command))
    circuit = uuid4()
    db.execute("INSERT INTO production.circuit_profile VALUES(%s,1,1200,20,true,%s,now())", (circuit, uid))
    db.execute("INSERT INTO production.circuit_binding VALUES(%s,1,'station',%s,true,800)", (circuit, printer))
    db.execute("INSERT INTO production.circuit_guard VALUES(%s,1)", (circuit,))
    event_epoch = db.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]
    enrollment = db.execute("SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
                            (printer,)).fetchone()[0]
    snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", "1"*64, "physical-1")
    session = "e"*32

    def report(evidence=snapshot, state="idle", connection=session):
        sample = datetime.now(timezone.utc).timestamp()
        obs = Observation("klipper", 1, 1, sample, sample, "online", state, None, (), connection, physical_snapshot=evidence)
        with pg_store["service"].write.task("production_ingest") as tx:
            production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)

    report()
    path = "fleet/" + printer + "/readiness"
    preview = call(operator, "POST", path, json={"review_plate_id": str(plate)})
    assert preview.status_code == 200, preview.text
    body = {k:v for k,v in preview.json().items() if k != "outcome"}
    body["checklist"] = dict(bed_cleared=True, plate_checked=True, tool_checked=True, filament_checked=True, area_safe=True)
    return call, db, operator, foreign, viewer, path, body, report, command, epoch


@pytest.mark.parametrize("change", ["expiry", "mapping", "door", "restart", "external", "unknown", "none"])
def test_readiness_at_final_start_boundary(station, change):
    from dataclasses import replace

    call, db, operator, foreign, viewer, path, body, report, command, epoch = station
    assert call(viewer, "POST", path, json=body).status_code == 403
    assert call(foreign, "POST", path, json=body).status_code == 404
    assert call(operator, "POST", path, json={**body,"checklist":{**body["checklist"],"bed_cleared":False}}).status_code == 422
    result = call(operator, "POST", path, json=body)
    assert result.status_code == 201, result.text
    ready = result.json()["readiness_id"]
    evidence = PhysicalSnapshot(**body["snapshot"])
    if change == "expiry":
        db.execute("UPDATE production.readiness SET checked_at=now()-interval '16 minutes',expires_at=now()-interval '1 second' "
                   "WHERE readiness_id=%s", (ready,))
    elif change == "mapping":
        report(replace(evidence, mapping="mapping-2"))
    elif change == "door":
        report(replace(evidence, physical_revision="door-opened"))
    elif change == "restart":
        report(connection="f"*32)
    elif change == "external":
        report(state="printing")
    elif change == "unknown":
        report(None)

    def consume():
        return db.execute("SELECT production.consume_start_readiness(%s,%s,%s)", (command, ready, epoch)).fetchone()[0]

    with db.transaction():
        if change == "none":
            with pytest.raises(RuntimeError):
                with db.transaction():
                    assert consume()
                    raise RuntimeError("simulated admission transaction rollback")
            assert consume()
            # Model the outer sender transaction committing the claimed command boundary.
            db.execute("UPDATE production.command_outbox SET send_admitted_at=clock_timestamp() WHERE command_id=%s", (command,))
        assert not consume()
    assert db.execute("SELECT consumed_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s", (ready,)).fetchone() == (change == "none",)
    assert db.execute("SELECT send_admitted_at IS NOT NULL FROM production.command_outbox WHERE command_id=%s", (command,)).fetchone() == (change == "none",)


def test_maintenance_lock_invalidates_and_release_requires_settled_claim(station):
    call, db, operator, _, _, path, body, _, _, _ = station
    assert call(operator, "POST", path, json=body).status_code == 201
    maintenance = path.replace("/readiness", "/maintenance")
    reviewed = call(operator, "POST", maintenance, json={"review":True}).json()
    assert (reviewed["maintenance_locked"], reviewed["revision"]) == (False, 1)
    held = call(operator, "POST", maintenance, json={"locked":True,"reason":"physical inspection","revision":1})
    assert held.status_code == 200 and held.json()["revision"] == 2
    assert call(operator, "POST", maintenance, json={"locked":False,"reason":"stale release","revision":1}).status_code == 409
    assert call(operator, "POST", maintenance, json={"locked":False,"reason":"inspection complete","revision":2}).status_code == 409
    assert call(operator, "POST", path, json=body).status_code == 409
    assert db.execute("SELECT count(*) FROM production.readiness WHERE invalidated_at IS NOT NULL").fetchone() == (1,)


def test_controls_require_current_matching_run_and_independent_intervention(station, pg_store):
    import hashlib
    from spoolwarden.enterprise.store.repos import production_jobs

    call, db, operator, foreign, _, path, body, _, command, epoch = station
    printer = path.split("/")[1]
    assert call(operator, "POST", path, json=body).status_code == 201
    start_token = db.execute("SELECT readiness_id FROM production.readiness WHERE printer_id=%s", (printer,)).fetchone()[0]
    actor = db.execute("SELECT actor_id FROM production.command_intent WHERE command_id=%s", (command,)).fetchone()[0]
    plate, attempt, printer, _, _, op = _paused_run(db, pg_store, actor, initial_phase="running")
    event_epoch = db.execute("SELECT event_epoch FROM production.control").fetchone()[0]
    enrollment = db.execute("SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
                            (printer,)).fetchone()[0]
    seen = datetime.now(timezone.utc)
    observation = uuid4()
    obs = Observation("klipper", 1, 2, seen.timestamp(), seen.timestamp(), "online", "paused", None, (), "e"*32)
    with pg_store["service"].write.task("production_ingest") as tx:
        production_runs.record(tx, printer, event_epoch, "collector", obs, [], enrollment)
    with pg_store["service"].write.task("production_run_observe") as tx:
        result = production_jobs.observe_attempt(tx, epoch=event_epoch, enrollment=enrollment, observation_id=observation,
            attempt_id=attempt, printer_id=printer, generation=1, run="run-42", state="paused",
            artifact_digest="1"*64, plate_id=plate, operation_id=op, occurred_at=seen, proof="correlated_run")
        assert result["outcome"] == "ok", result
    revision = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s",(attempt,)).fetchone()[0]

    def eligible(action, confirm=False, observed=observation, token=operator):
        with pg_store["service"].write.user(hashlib.sha256(token.encode()).digest()) as (tx, _):
            tx.cur.execute("SELECT api.production_manual_control_eligible(%s,%s,%s,%s,%s,%s)",
                           (action, attempt, revision, observed, confirm, epoch))
            return tx.cur.fetchone()[0]

    assert eligible("resume", True)
    assert eligible("cancel")
    assert not eligible("resume")
    assert not eligible("pause")
    assert not eligible("resume", True, start_token)
    assert not eligible("resume", True, token=foreign)
    assert not eligible("start", True)
    assert db.execute("SELECT count(*) FROM production.command_intent WHERE attempt_id=%s",(attempt,)).fetchone() == (1,)


def test_reassigned_station_cannot_clear_former_owners_live_claim(station, pg_store):
    import hashlib

    call, db, old_operator, _, _, path, _, _, cmd, _ = station
    printer = path.split("/")[1]
    maintenance = path.replace("/readiness", "/maintenance")
    with db.transaction(), db.cursor() as cur:
        new_owner, next_operator = _login(cur, "ready-new-owner", "administrator")
    old_owner, attempt = db.execute("SELECT owner_id,attempt_id FROM production.command_intent WHERE command_id=%s", (cmd,)).fetchone()
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    for uid, dept in ((old_owner,"first"),(new_owner,"second")):
        db.execute("INSERT INTO production.scope_domain VALUES(%s,'main','production')", (dept,))
        db.execute("INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                   "VALUES(%s,'',%s,'main','production')", (uid,dept))
        db.execute("INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope) "
                   "VALUES(%s,%s,'main','production')", (uid,dept))
    assert call(old_operator, "POST", maintenance, json={"locked":True,"reason":"inspection","revision":1}).status_code == 200
    db.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id=%s", (new_owner,printer))
    with pg_store["service"].read.user(hashlib.sha256(next_operator.encode()).digest(),consistency="fresh") as (tx,_):
        tx.cur.execute("SELECT attempt_id FROM v_self.production_attempt WHERE attempt_id=%s", (attempt,))
        assert tx.cur.fetchall() == []
    assert call(next_operator, "POST", maintenance, json={"review":True}).json()["revision"] == 2
    release = {"locked":False,"reason":"new owner inspection","revision":2}
    assert call(next_operator, "POST", maintenance, json=release).status_code == 409
    db.execute("UPDATE production.execution_claim SET state='uncertain' WHERE claim_id="
               "(SELECT claim_id FROM production.command_intent WHERE command_id=%s)", (cmd,))
    assert call(next_operator, "POST", maintenance, json=release).status_code == 409
    db.execute("UPDATE production.execution_claim SET state='released' WHERE claim_id="
               "(SELECT claim_id FROM production.command_intent WHERE command_id=%s)", (cmd,))
    result = call(next_operator, "POST", maintenance, json=release)
    assert result.status_code == 200 and result.json()["revision"] == 3
    assert call(next_operator, "POST", maintenance, json=release).status_code == 409


@pytest.mark.parametrize("observed_state", ["idle", "printing"])
def test_configuration_reversion_requires_new_review(station, pg_store, observed_state):
    from dataclasses import replace

    call, db, operator, _, _, path, body, report, cmd, _ = station
    snapshot = PhysicalSnapshot(**body["snapshot"])
    token = call(operator, "POST", path, json=body)
    assert token.status_code == 201
    report(replace(snapshot, configuration="2"*64), state=observed_state)
    report(snapshot)
    printer = path.split("/")[1]
    assert db.execute("SELECT config_digest,configuration_floor FROM production.printer_profile WHERE printer_id=%s",
                      (printer,)).fetchone() == ("2"*64, 2)
    assert db.execute("SELECT invalidated_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s",
                      (token.json()["readiness_id"],)).fetchone() == (True,)
    db.execute("UPDATE production.printer_profile SET config_digest=%s WHERE printer_id=%s", (snapshot.configuration,printer))
    assert db.execute("SELECT configuration_floor FROM production.printer_profile WHERE printer_id=%s", (printer,)).fetchone() == (3,)
    assert call(operator, "POST", path, json=body).status_code == 409
    attempt = db.execute("SELECT attempt_id FROM production.command_intent WHERE command_id=%s",(cmd,)).fetchone()[0]
    with pg_store["service"].write.task("production_ingest") as tx:
        tx.cur.execute("SELECT api.production_dispatch_configuration(%s,%s,%s)", (printer,attempt,snapshot.configuration))
        assert tx.cur.fetchone() == (False,)


@pytest.mark.parametrize("between_jobs", [False, True], ids=["assigned-checklist", "idle-drift"])
def test_registered_klipper_station_signed_feed_drives_mounted_checklist(station, pg_store, monkeypatch, between_jobs):
    import base64
    import json
    import time
    from types import SimpleNamespace
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from psycopg.types.json import Jsonb
    from spoolwarden import config
    from spoolwarden.bridge import family, registry
    from spoolwarden.bridge.klipper.manager import KlipperFamily, _Conn
    from spoolwarden.bridge.klipper.adapters.happyhare import HappyHare
    from spoolwarden.plugins.print_management.external_runs import ExternalRuns
    from spoolwarden.plugins.print_management.station_feed import SIGNALS

    call, db, operator, foreign, _, path, body, _, _, _ = station
    pid = path.split("/")[1]
    qualification = body["qualification_id"]
    if between_jobs:
        from test_enterprise_pg_manual_storage import _plan

        owner = db.execute("SELECT owner_id FROM production.printer_profile WHERE printer_id=%s", (pid,)).fetchone()[0]
        plate, approval, qualification, pid = _plan(db, owner)
        path = "fleet/" + pid + "/readiness"
        body = {**body, "plate_id":str(plate), "qualification_id":str(qualification)}
    cfg = config.load()
    cfg["modules"]["klipper"] = True
    config.save(cfg)
    key = Ed25519PrivateKey.generate()
    epoch = db.execute("SELECT event_epoch FROM production.control").fetchone()[0]
    generation = db.execute("SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
                            (pid,)).fetchone()[0]
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    policy = {"epoch":str(epoch),"generation":1,"enrollment":generation,"signals":sorted(SIGNALS),
              "public_key":base64.b64encode(public).decode()}
    mode = "valid"
    calls = []

    class StationTransport:
        def _call(self, method, route, *, query):
            assert (method,route) == ("GET","/server/spoolwarden/readiness")
            calls.append(query.copy())
            if mode == "absent":
                return {}
            target = dict(query)
            signals = sorted(SIGNALS)
            if mode == "other-printer":
                target["printer"] = "other"
            if mode == "old-session":
                target["session"] = "a"*32
            if mode == "incomplete":
                signals.remove("door")
            frame = {"challenge":target,"signals":signals,"snapshot":body["snapshot"],"sampled_at":time.time()}
            message = json.dumps(frame, sort_keys=True, separators=(",",":")).encode("ascii")
            signature = (key if mode != "wrong-key" else Ed25519PrivateKey.generate()).sign(message)
            return {"frame":frame, "signature":base64.b64encode(signature).decode()}

    record = registry.Printer(serial=pid, family="klipper", configured=True)
    monkeypatch.setattr(registry, "load", lambda: {pid:record})
    manager = KlipperFamily(None, mr_factory=lambda *a, **kw: StationTransport())
    conn = _Conn(manager, record)
    manager._conns[pid] = conn
    conn.state = "connected"
    conn.sub = SimpleNamespace(connected=True,drops=0)
    monkeypatch.setattr(manager, "model", lambda printer: (None, None, HappyHare()))
    collector = ExternalRuns(family.Printers(klipper=manager).production_fleet)

    def read():
        conn._on_status({"print_stats":{"state":"standby"}, "mmu":{"gate_status":[1,1]}})
        collector.tick()
        return call(operator,"POST",path,json={"review_plate_id":body["plate_id"]})

    assert read().status_code == 404 and not calls
    db.execute("INSERT INTO production.profile_qualification(printer_id,registration_generation,profile_revision,configuration_revision,"
               "configuration_digest,evidence_digest,reviewer_id,station_policy) SELECT printer_id,registration_generation,profile_revision,"
               "configuration_revision,configuration_digest,evidence_digest,reviewer_id,%s FROM production.profile_qualification "
               "WHERE qualification_id=%s", (Jsonb(policy),body["qualification_id"]))
    for mode in ("absent","wrong-key","old-session","other-printer","incomplete"):
        assert read().status_code == 404, mode
    mode = "valid"
    reviewed = read()
    assert len({c["nonce"] for c in calls}) == len(calls) == 6
    if not between_jobs:
        assert reviewed.status_code == 200, reviewed.text
        fresh = {k:v for k,v in reviewed.json().items() if k != "outcome"}
        assert fresh["snapshot"] == body["snapshot"]
        assert call(operator,"POST",path,json={**fresh,"checklist":body["checklist"]}).status_code == 201
        return
    assert reviewed.status_code == 404
    assert db.execute("SELECT count(*) FROM production.attempt WHERE printer_id=%s", (pid,)).fetchone() == (0,)

    def approval_still_valid():
        basis = {"authority":"spool","spool":"7","marker":"birth","missing_reason":"not_reported","usage_input_id":"ch0",
                 "rates":{k:{"missing_reason":"not_configured"} for k in ("tariff","labor","machine","overhead")}}
        with pytest.raises(RuntimeError, match="rollback eligibility probe"):
            with pg_store["service"].write.task("production_cost_capture") as tx:
                tx.cur.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",
                               (uuid4(),plate,approval,qualification,Jsonb(basis)))
                eligible = tx.cur.fetchone()[0]
                raise RuntimeError("rollback eligibility probe")
        return eligible

    assert approval_still_valid()
    body["snapshot"] = {**body["snapshot"], "configuration":"2"*64}
    assert read().status_code == 404
    profile = "SELECT revision,configuration_floor,config_digest FROM production.printer_profile WHERE printer_id=%s"
    assert db.execute(profile, (pid,)).fetchone() == (2,2,"2"*64)
    assert not approval_still_valid()
    fresh_enrollment = db.execute("SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s",
                                  (pid,)).fetchone()[0]
    assert fresh_enrollment == generation+1
    body["snapshot"] = {**body["snapshot"], "configuration":"1"*64}
    previous_calls = len(calls)
    assert read().status_code == 404 and len(calls) == previous_calls
    assert db.execute(profile, (pid,)).fetchone() == (2,2,"2"*64)
    # The new configuration and enrollment need independent station review before its next signed report counts.
    policy = {**policy, "enrollment":fresh_enrollment}
    db.execute("INSERT INTO production.profile_qualification(printer_id,registration_generation,profile_revision,configuration_revision,"
               "configuration_digest,evidence_digest,reviewer_id,station_policy) VALUES(%s,1,2,2,%s,%s,%s,%s)",
               (pid,"2"*64,"3"*64,owner,Jsonb(policy)))
    assert read().status_code == 404 and len(calls) == previous_calls+1
    assert calls[-1]["epoch"] == str(epoch) and calls[-1]["enrollment"] == fresh_enrollment
    assert db.execute(profile, (pid,)).fetchone() == (3,3,"1"*64)
    assert not approval_still_valid()
    facts = db.execute("SELECT payload FROM production.private_event WHERE printer_id=%s AND source='configuration_drift' "
                       "ORDER BY occurred_at", (pid,)).fetchall()
    assert [(f["event_epoch"], f["enrollment"], f["approved_configuration_digest"], f["observed_configuration_digest"])
            for (f,) in facts] == [(str(epoch),generation,"1"*64,"2"*64),(str(epoch),fresh_enrollment,"2"*64,"1"*64)]
    assert db.execute("SELECT count(*) FROM production.attempt WHERE printer_id=%s", (pid,)).fetchone() == (0,)

    # The mounted feed uses both the retained owner and the current scoped station enrollment.
    project,pool = db.execute("SELECT coalesce(project_id,''),pool_id FROM production.printer_profile WHERE printer_id=%s",
                              (pid,)).fetchone()
    db.execute("INSERT INTO production.scope_domain VALUES('lab','site','station')")
    db.execute("INSERT INTO production.scope_project_map VALUES(%s,%s,'lab','site','station')",(owner,project))
    db.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','station','')",(owner,))
    if pool is not None:
        db.execute("INSERT INTO production.scope_pool_map VALUES(%s,%s,%s,'floor')",(owner,project,pool))
        db.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','station','floor')",(owner,))
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    retained = {str(r[0]) for r in db.execute("SELECT event_id FROM production.private_event "
                "WHERE printer_id=%s AND source='configuration_drift'",(pid,))}
    assert len(retained) == 2
    malformed = db.execute("INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,"
        "source,source_key,payload) SELECT kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,%s,"
        "payload||jsonb_build_object('attempt_id',%s::uuid) FROM production.private_event WHERE event_id=%s RETURNING event_id",
        (str(uuid4()),uuid4(),next(iter(retained)))).fetchone()[0]

    def ids(token):
        response = call(token,"GET","events")
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["events"]}

    assert retained <= ids(operator)
    assert str(malformed) not in ids(operator)
    assert retained.isdisjoint(ids(foreign))
    db.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope=%s",(owner,"floor" if pool else ""))
    assert retained.isdisjoint(ids(operator))
