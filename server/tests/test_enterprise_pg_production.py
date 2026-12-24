"""Production storage uses the owner migration, sealed views and two independent outboxes."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.repos import production


def _record(conn, key, owner_id="operator"):
    return conn.execute(
        "INSERT INTO production.private_event "
        "(kind,owner_id,occurred_at,source,source_key,payload) "
        "VALUES ('job.held',%s,now(),'scheduler',%s,'{}') "
        "RETURNING event_epoch,stream_sequence,event_id", (owner_id, key),
    ).fetchone()


def test_durable_drain_never_discloses_guards(pg_role_conn):
    import psycopg

    owner = pg_role_conn("sw_owner", autocommit=True)
    reader = pg_role_conn("sw_service_r", autocommit=True)
    def clear():
        return reader.execute("SELECT ctx.production_drain_clear()").fetchone()[0]

    assert clear()
    owner.execute("UPDATE production.control SET admission_open=true")
    assert not clear()
    owner.execute("UPDATE production.control SET admission_open=false")
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                  "VALUES ('printer','owner',0,1)")
    owner.execute("INSERT INTO production.work_guard VALUES (%s,'printer','active')", (uuid4(),))
    assert not clear()
    owner.execute("UPDATE production.work_guard SET state='uncertain'")
    assert not clear()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        reader.execute("SELECT * FROM production.work_guard")
    owner.execute("DELETE FROM production.work_guard")
    assert clear()


def test_private_journal_receipt_atomic_and_ordered(pg_role_conn):
    import psycopg

    owner = pg_role_conn("sw_owner", autocommit=True)
    epoch, seq, eid = _record(owner, "first")
    with pytest.raises(psycopg.errors.UniqueViolation), owner.transaction():
        _record(owner, "rolled-back")
        _record(owner, "first")
    assert _record(owner, "second")[:2] == (epoch, seq + 1)
    assert owner.execute("SELECT count(*) FROM production.private_outbox").fetchone() == (2,)
    assert owner.execute("SELECT event_id FROM production.private_outbox WHERE event_id=%s", (eid,)).fetchone() == (eid,)
    assert owner.execute("SELECT count(*) FROM production.health_projection").fetchone() == (0,)
    tables = restore.restore_data_tables()
    assert {"production.private_event", "production.private_outbox", "production.health_projection"} <= tables
    assert "production.control" not in tables


def test_production_scope_requires_verified_identity_and_grant(pg_role_conn):
    import psycopg
    from test_enterprise_pg_ctx_catalog_grants import _seed_policy, _seed_role, _seed_session, _seed_user

    from spoolwarden.enterprise.store.repos import roles

    owner = pg_role_conn("sw_owner", autocommit=True)
    action = "production.events.view"
    storage_key = "production.events__view"
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur)
        cur.execute("SELECT canonical_key FROM policy.function WHERE name=%s", (storage_key,))
        assert cur.fetchone() == (action,)
        _seed_role(cur, "section-only", {})
        cur.execute("INSERT INTO policy.role_grant VALUES ('section-only','section','production',2)")
        uid = _seed_user(cur, "production-viewer", "section-only")
        token = _seed_session(cur, uid)
        epoch, _, own = _record(owner, "mine", uid)
        _record(owner, "foreign", "other")

    def page(reader, cursor, token):
        with reader.transaction(), reader.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            return production.events_after(SimpleNamespace(cur=cur), cursor, 0)

    reader = pg_role_conn("sw_service_r", autocommit=True)
    web = pg_role_conn("sw_web_r", autocommit=True)
    assert page(reader, epoch, token) == page(reader, uuid4(), token) == []
    helper = pg_role_conn("sw_helper_w", autocommit=True)
    with helper.transaction(), helper.cursor() as cur:
        role = roles.update_role(SimpleNamespace(cur=cur), "section-only", functions={action: 1})
        assert role.functions == {action: 1}
    with pytest.raises(ValueError, match="unknown production permission"), helper.transaction(), helper.cursor() as cur:
        roles.update_role(SimpleNamespace(cur=cur), "section-only", functions={storage_key: 2})
    with owner.transaction(), owner.cursor() as cur:
        token = _seed_session(cur, uid)
    assert [event.event_id for event in page(reader, epoch, token)] == [own]
    with pytest.raises(production.EventCursorResetRequired):
        page(reader, uuid4(), token)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):    # the web unit does not read production data
        page(web, epoch, token)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        web.execute("SELECT * FROM v_self.production_event")
    for conn in (reader, web):
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            cur.execute("SELECT ctx.has(%s,1::smallint),ctx.has(%s,1::smallint)", (action, storage_key))
            assert cur.fetchone() == (True, False)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM production.private_event")

    owner.execute("UPDATE production.control SET event_epoch=gen_random_uuid(),last_sequence=0")
    new_epoch = owner.execute("SELECT event_epoch FROM production.control").fetchone()[0]
    assert page(reader, new_epoch, token) == []
    with pytest.raises(production.EventCursorResetRequired):
        page(reader, epoch, token)
    # Older role editors replace all function grants using only the actions they know.
    owner.execute("DELETE FROM policy.role_grant WHERE role_id='section-only' AND scope='function'")
    with owner.transaction(), owner.cursor() as cur:
        token = _seed_session(cur, uid)
    assert page(reader, epoch, token) == page(reader, new_epoch, token) == []
    flags = dict(owner.execute("SELECT relname, relrowsecurity AND relforcerowsecurity FROM pg_class "
                               "WHERE relnamespace='production'::regnamespace AND relkind='r'").fetchall())
    assert set(flags) == {
        "control", "work_guard", "printer_profile", "endpoint_binding", "private_event",
        "artifact", "job", "private_outbox", "health_projection", "artifact_access",
        "external_run", "observation_checkpoint", "usage_receipt", "gateway_endpoint",
        "endpoint_target_revision", "artifact_reference", "artifact_approval", "profile_qualification",
        "plate", "circuit_profile", "circuit_guard", "circuit_binding", "printer_guard",
        "spool_guard", "cost_basis_snapshot", "attempt", "readiness", "execution_claim",
        "material_reservation", "command_intent", "command_outbox", "admission_context",
        "idempotency_receipt", "receipt_tombstone", "usage_input", "upload_session",
        "artifact_blob", "artifact_chunk", "upload_chunk",
        "file_retention", "artifact_blob_cleaned",
        "lifecycle_edge", "lifecycle_fact", "job_review", "submission_question", "submission_review",
        "run_inspection", "run_observation", "submission_archive",
        "scope_deployment", "scope_domain", "scope_membership", "scope_project_map", "scope_pool_map",
        "material_load_review", "inventory_authority", "usage_source", "usage_link", "inventory_epoch_review",
        "scope_context_resolution", "artifact_blob_hold",
        "gateway_client_binding", "gateway_protocol_profile", "gateway_endpoint_profile",
        "gateway_virtual_file", "gateway_media_ticket",
        "assignment_rule_set", "assignment_decision", "provisional_load_plan",
        "reservation_reconciliation_event", "assignment_outbox_cursor",
        "external_exclusion_qualification", "automation_grant", "automation_latch",
        "work_order", "operator_task", "shift_handoff",
        "meter_source", "meter_binding", "telemetry_sample", "telemetry_ingest_loss",
        "tariff_version", "energy_interval", "energy_allocation",
        "maintenance_schedule", "maintenance_counter", "maintenance_due", "maintenance_service_log",
        "report_rollup", "export_job",
    }
    assert all(flags.values())


def test_shared_catalogue_separates_health_from_private_journal(pg_role_conn):
    import psycopg

    owner = pg_role_conn("sw_owner", autocommit=True)
    writer = pg_role_conn("sw_service_w", autocommit=True)
    kind = "extension.print_management.service_status"
    assert owner.execute("SELECT security FROM audit.kind WHERE name=%s", (kind,)).fetchone() == (False,)
    assert owner.execute("SELECT count(*) FROM audit.kind WHERE name='job.held'").fetchone() == (0,)
    for sql in ("INSERT INTO audit.kind(name,security) VALUES ('job.held',false)",
                "UPDATE audit.kind SET security=true WHERE name='extension.print_management.service_status'",
                "INSERT INTO production.health_projection(state,reason) VALUES ('available','ready')"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            writer.execute(sql)
    pub = owner.execute("INSERT INTO production.health_projection(state,reason) "
                        "VALUES ('available','ready') RETURNING projection_id").fetchone()[0]
    append = ("SELECT api.event_append(now(),%s,'info',%s,ARRAY['hub'],NULL,NULL,"
              "ARRAY['state','reason','projection_id'],%s,NULL)")
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        writer.execute(append, ("job.held", ["hub"], ["available","ready",str(pub)]))
    for subject, values in [(["hub","private-printer"], ["available","ready",str(pub)]),
                            (["hub"], ["available","ready",str(uuid4())])]:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            writer.execute(append, (kind, subject, values))
    assert writer.execute(append, (kind, ["hub"], ["available","ready",str(pub)])).fetchone()[0] > 0


def test_production_restore_rotates_epoch_and_preserves_journal(pg_cluster, pg_db, pg_role_conn, tmp_path):
    from test_enterprise_pg_ctx_catalog_grants import _seed_role, _seed_session
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy, _seed_user

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    action = "production.events.view"
    storage_key = "production.events__view"
    catalogue = "SELECT canonical_key FROM policy.function WHERE name=%s"
    assert owner.execute(catalogue, (storage_key,)).fetchone() == (action,)
    with owner.cursor() as cur:
        _seed_role(cur, "print-archive", {storage_key: 1})
    owner.execute("INSERT INTO policy.role_grant VALUES ('print-archive','section','production',2)")
    uid = "usr_print000000001"
    _seed_user(owner, uid, "print-viewer", role_id="print-archive")
    historical_uid = "usr_removedprint"
    _seed_user(owner, historical_uid, "removed-print")
    historical_artifact = owner.execute("INSERT INTO production.artifact(owner_id,byte_length,digest) "
                                        "VALUES (%s,0,%s) RETURNING artifact_id",
                                        (historical_uid, "0" * 64)).fetchone()[0]
    historical_job = owner.execute("INSERT INTO production.job(owner_id,artifact_id) VALUES (%s,%s) RETURNING job_id",
                                   (historical_uid, historical_artifact)).fetchone()[0]
    old_epoch, old_seq, event_id = _record(owner, "archived")
    owner.execute("UPDATE production.control SET admission_open=true")
    owner.execute("UPDATE production.private_outbox SET delivered_at=now() WHERE event_id=%s", (event_id,))
    owner.commit()
    _release(owner)
    dump = tmp_path / "print.dump"
    _dump(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner", autocommit=True)
    owner.execute("DELETE FROM identity.app_user WHERE id=%s", (historical_uid,))
    owner.execute("DELETE FROM policy.role_grant WHERE role_id='print-archive' AND scope='function'")
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                  "VALUES ('recent','owner',1,1)")
    owner.execute("INSERT INTO production.work_guard VALUES (%s,'recent','uncertain')", (uuid4(),))
    _release(owner)
    result = _run(pg_cluster, pg_db, tmp_path, dump, "restore-print")
    assert result.ok
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT 1 FROM identity.app_user WHERE id=%s", (historical_uid,)).fetchone() is None
    assert owner.execute("SELECT owner_id,artifact_id FROM production.job WHERE job_id=%s",
                         (historical_job,)).fetchone() == (historical_uid, historical_artifact)
    assert owner.execute("SELECT event_epoch,stream_sequence FROM production.private_event "
                         "WHERE event_id=%s", (event_id,)).fetchone() == (old_epoch, old_seq)
    assert owner.execute("SELECT delivered_at IS NOT NULL FROM production.private_outbox "
                         "WHERE event_id=%s", (event_id,)).fetchone() == (True,)
    new_epoch, admission_open = owner.execute("SELECT event_epoch,admission_open FROM production.control").fetchone()
    assert new_epoch != old_epoch and not admission_open
    assert owner.execute("SELECT count(*) FROM production.work_guard").fetchone() == (0,)
    reader = pg_role_conn("sw_service_r", autocommit=True)
    assert reader.execute("SELECT ctx.production_drain_clear()").fetchone() == (False,)
    assert _record(owner, "after-restore")[:2] == (new_epoch, 1)
    # The owner migration reinstalls the mapping. The live revocation still applies.
    assert owner.execute(catalogue, (storage_key,)).fetchone() == (action,)
    with owner.transaction(), owner.cursor() as cur:
        token = _seed_session(cur, uid)
    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (token,))
        cur.execute("SELECT ctx.has(%s,1::smallint)", (action,))
        assert cur.fetchone() == (False,)
    assert owner.execute("SELECT scope,level FROM policy.role_grant WHERE role_id='print-archive'").fetchall() == [
        ("section", 2)]

def test_shared_history_survives_descriptor_removal_without_private_data(pg_store, pg_role_conn, monkeypatch):
    from spoolwarden import alerts_api, config, event_kinds, events, rules
    from spoolwarden.setup_console.history_tab import _export_enterprise_activity

    config.save({"modules": {"enterprise": True}})
    kind = "extension.print_management.service_status"
    with pg_role_conn("sw_owner") as owner:
        _, _, private_id = _record(owner, "private-source", "private-owner")
        _, _, other_id = _record(owner, "second-source", "second-owner")
        projection_id = owner.execute("INSERT INTO production.health_projection(state,reason) "
                                      "VALUES ('degraded','draining') RETURNING projection_id").fetchone()[0]
    data = {"state": "degraded", "reason": "draining", "projection_id": str(projection_id)}
    saved = events.write(kind, {"type": "hub"}, {"type": "hub"}, data)
    registry = rules.build_registry((rules.ActionSpec("fixture.notice"),))
    public_rule = rules.Rule("health", kind, (), "fixture.notice", enabled=True)
    assert rules.matching((public_rule,), registry, saved)[0].event_id == saved["id"]
    private_rule = rules.Rule("private", "job.held", (), "fixture.notice", enabled=True)
    with pytest.raises(ValueError, match="operational event"):
        rules.compile_rules((private_rule,), registry)
    alerts = alerts_api.events_answer(since=saved["id"] - 1, hub=True)
    exported = _export_enterprise_activity()
    monkeypatch.setattr(event_kinds, "contributed_kinds", lambda: {})
    page = events.read(since=saved["id"] - 1, newest=10)["events"]
    visible, = [event for event in page if event["kind"] == kind]
    assert visible["id"] == saved["id"] and visible["data"] == data
    assert visible["subject"] == {"type": "hub", "id": "", "name": ""}
    assert visible["actor"] == {"type": "hub", "id": "", "name": ""}
    for marker in ("job.held", "private-source", "private-owner", "second-source", "second-owner", str(private_id), str(other_id)):
        assert marker not in str(page) and marker not in str(alerts) and marker not in exported
