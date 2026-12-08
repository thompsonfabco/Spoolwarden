"""AT-088 read-only qualification replay over published immutable bytes and persisted approval/epoch state."""
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from spoolwarden import config, inventory_identity
from spoolwarden.bridge.family import Printers
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.enterprise.store.repos import production_manual as manual
from spoolwarden.inventory_port import SpoolmanInventory
from spoolwarden.plugins.print_management import artifact_store, dispatch_ports as ports, service
from test_enterprise_pg_manual_storage import _Inventory
from test_print_management_dispatch_ports import Client
from test_print_management_uploads import _LINUX_INTAKE, declaration, uploads


@_LINUX_INTAKE
def test_observed_drift_survives_reversion_and_new_provider(uploads, pg_store, monkeypatch):
    call, db, alice, bob, _ = uploads
    cfg = config.load()
    config.save(cfg)
    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    data = b"; isolated immutable reference\n"
    upload = "uploads/" + call(alice, "POST", "uploads", json=declaration(data)).json()["upload_id"]
    assert call(alice, "PUT", upload+"/chunks", content=data, headers={"Upload-Offset":"0"}).status_code == 200
    final = call(alice, "POST", upload+"/finalize")
    assert final.status_code == 200 and final.json()["disposition"] == "validated", final.text
    artifact = final.json()["artifact_id"]
    ref, uid, project, policy = db.execute("SELECT reference_id,owner_id,project_key,policy_revision FROM "
        "production.artifact_reference WHERE artifact_id=%s AND NOT quarantined", (artifact,)).fetchone()
    device = Client()
    fingerprint = ports._configuration(device)[0]
    printer = "isolated-klipper"
    db.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,revision,"
               "config_digest) VALUES(%s,%s,%s,1,1,%s)", (printer,uid,project,fingerprint))
    db.execute("UPDATE production.control SET recovery_hold=false,admission_open=true WHERE singleton")
    job = db.execute("INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,%s,%s) RETURNING job_id",
                     (uid,project,artifact)).fetchone()[0]

    def approve(revision, profile_revision):
        plate = db.execute("INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal) "
            "VALUES(%s,%s,%s,%s,%s) RETURNING plate_id", (job,artifact,uid,project,revision)).fetchone()[0]
        approval = db.execute("INSERT INTO production.artifact_approval(reference_id,artifact_id,owner_id,project_key,"
            "reviewer_id,configuration_digest,configuration_revision,policy_revision,expires_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,now()+interval '1 hour') RETURNING approval_id",
            (ref,artifact,uid,project,uid,fingerprint,revision,policy)).fetchone()[0]
        qualification = db.execute("INSERT INTO production.profile_qualification(printer_id,registration_generation,"
            "profile_revision,configuration_revision,configuration_digest,evidence_digest,reviewer_id) "
            "VALUES(%s,1,%s,%s,%s,%s,%s) RETURNING qualification_id",
            (printer,profile_revision,revision,fingerprint,fingerprint,uid)).fetchone()[0]
        attempt = uuid4()
        inventory = _Inventory()
        assert manual.prepare_attempt(provider=SpoolmanInventory(inventory),attempt=attempt,plate=plate,
            approval=approval,qualification=qualification,authority=inventory_identity.dataset_id("spoolman",inventory.base_url,False),
            spool_id=7,marker="original",currency="USD",currency_revision="fixture/1",usage_input_id="fixture")
        return attempt, plate

    def ready(plate, revision):
        return db.execute("INSERT INTO production.readiness(printer_id,plate_id,owner_id,project_key,checker_id,"
            "idle_generation,configuration_revision,tool_slot,expires_at) VALUES(%s,%s,%s,%s,%s,1,%s,'A',"
            "now()+interval '1 hour') RETURNING readiness_id",(printer,plate,uid,project,uid,revision)).fetchone()[0]

    def claim(pid, attempt, _operation):
        assert pid == printer
        row = db.execute("SELECT ar.digest,ar.byte_length,a.configuration_digest,a.configuration_revision "
            "FROM production.attempt a JOIN production.artifact ar USING(artifact_id) "
            "JOIN production.artifact_approval ap USING(approval_id) WHERE a.attempt_id=%s AND a.printer_id=%s",
            (attempt,pid)).fetchone()
        return ports.DispatchReview(*row)

    def new_port():
        family = object.__new__(KlipperFamily)
        monkeypatch.setattr(family, "_need", lambda pid: SimpleNamespace(client=device))
        dispatcher = Printers(klipper=family)
        monkeypatch.setattr(dispatcher, "family_of", lambda *_a, **_kw: "klipper")
        return dispatcher.production_dispatch_port(printer)

    monkeypatch.setattr(ports, "_authorize_dispatch", claim)  # Substitute only the future physical send authority.
    monkeypatch.setattr(ports, "_open", lambda enrolled, *a, **kw: enrolled.open(*a, **kw))
    attempt, plate = approve(1, 1)
    old_ready = ready(plate, 1)
    port = new_port()
    _, objects = artifact_store._directories()
    blob = objects / hashlib.sha256(data).hexdigest()
    with blob.open("rb") as frozen:
        assert port.stage(attempt,frozen)["state"] == "verified"
    device.settings["gcode_macro reviewed"]["gcode"] = "; drift"
    observed = ports._configuration(device)[0]
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    assert db.execute("SELECT invalidated_at IS NOT NULL FROM production.readiness WHERE readiness_id=%s",
                      (old_ready,)).fetchone() == (True,)
    assert db.execute("SELECT revision,configuration_floor FROM production.printer_profile WHERE printer_id=%s",
                      (printer,)).fetchone() == (2,2)
    first_transition = db.execute("SELECT configuration_changed_at FROM production.printer_profile WHERE printer_id=%s",
                                  (printer,)).fetchone()[0]
    device.settings["gcode_macro reviewed"]["gcode"] = "; reviewed"
    port = new_port()
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    assert device.writes == ["stage"]
    # Simulate independent enrollment review of the original bytes after reversion; old approval stays stale.
    db.execute("UPDATE production.printer_profile SET config_digest=%s,revision=revision+1 WHERE printer_id=%s",
               (fingerprint,printer))
    assert db.execute("SELECT revision,configuration_floor FROM production.printer_profile WHERE printer_id=%s",
                      (printer,)).fetchone() == (3,3)
    with pytest.raises(psycopg.errors.CheckViolation, match="obsolete configuration review"), db.transaction():
        approve(2,3)
    replacement, replacement_plate = approve(3,3)
    with blob.open("rb") as frozen, pytest.raises(ports.DispatchHeld):
        port.stage(replacement,frozen)
    ready(replacement_plate,3)
    with blob.open("rb") as frozen:
        assert port.stage(replacement,frozen)["state"] == "verified"
    with pytest.raises(ports.DispatchHeld):
        port.start(attempt)
    assert device.writes == ["stage","stage"]
    # Re-review has overwritten the current profile fingerprint. The scoped immutable evidence retains both hashes.
    records = db.execute("SELECT event_id,owner_id,project_id,printer_id,occurred_at,payload FROM production.private_event "
        "WHERE source='configuration_drift' AND source_key=%s", (str(attempt),)).fetchall()
    assert len(records) == 1
    ident, owner, scope, target, occurred, payload = records[0]
    assert (owner, scope, target) == (uid, project or None, printer)
    changed = db.execute("SELECT configuration_changed_at FROM production.printer_profile WHERE printer_id=%s",
                         (printer,)).fetchone()[0]
    assert occurred == first_transition < changed
    old_approval, old_qualification = db.execute("SELECT approval_id,qualification_id FROM production.attempt "
        "WHERE attempt_id=%s", (attempt,)).fetchone()
    assert payload == {"reason":"effective_configuration_drift","attempt_id":str(attempt),
        "approval_id":str(old_approval),"qualification_id":str(old_qualification),"registration_generation":1,
        "profile_revision":1,"configuration_revision":1,"approved_configuration_digest":fingerprint,
        "observed_configuration_digest":observed}
    for token, expected in ((alice,[(payload,)]), (bob,[])):
        with pg_store["service"].read.user(hashlib.sha256(token.encode()).digest(), consistency="fresh") as (tx,_):
            tx.cur.execute("SELECT payload FROM v_self.production_event WHERE event_id=%s", (ident,))
            assert tx.cur.fetchall() == expected
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE production.private_event SET occurred_at=now() WHERE event_id=%s", (ident,))
    db.execute("UPDATE production.control SET recovery_hold=true WHERE singleton")
    assert not ports._record_configuration(printer,replacement,fingerprint)
    assert db.execute("SELECT payload FROM production.private_event WHERE event_id=%s",(ident,)).fetchone() == (payload,)

