"""PostgreSQL contracts for unattended production workers and their independent progress."""
from datetime import timedelta
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store import PermissionDenied
from spoolwarden.enterprise.store.repos import production_analytics as repo
from spoolwarden.plugins.print_management.analytics_rollup import compute_report_rollup
from test_enterprise_pg_ctx_catalog_grants import _seed_policy, _seed_role, _seed_user


@pytest.fixture
def owner(pg_role_conn):
    """Fixture setup and independent observation only. Workers use the service handle."""
    return pg_role_conn("sw_owner", autocommit=True)


def _event(owner, key):
    epoch, sequence, event = owner.execute(
        "INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, occurred_at, "
        "source, source_key, payload) VALUES ('job.held','operator','work','east',now(),"
        "'scheduler',%s,'{\"reason\":\"review\"}') RETURNING event_epoch,stream_sequence,event_id",
        (key,),
    ).fetchone()
    return dict(event_epoch=str(epoch), stream_sequence=sequence, event_id=str(event),
                event_kind="job.held", owner_id="operator", project_key="work", pool_id="east",
                payload={"reason": "review"})


def _ack(tx, event):
    return repo.advance_webhook_cursor(tx, event["event_epoch"], event["stream_sequence"])


def test_webhook_cursor_commits_independently_of_other_consumers(owner, pg_store):
    task = pg_store["service"].write.task
    first = _event(owner, "first")
    owner.execute("UPDATE production.private_outbox SET delivered_at=now()")
    second = _event(owner, "second")
    markers = "SELECT event_id, delivered_at FROM production.private_outbox ORDER BY event_id"
    before = owner.execute(markers).fetchall()
    with pytest.raises(RuntimeError, match="rollback checkpoint"):
        with task("production_webhook_delivery") as tx:
            assert repo.webhook_events(tx, limit=1) == [first]
            assert _ack(tx, first) is True
            raise RuntimeError("rollback checkpoint")
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx, limit=1) == [first]
        assert _ack(tx, first) is True
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx) == [second]
        assert _ack(tx, second) is True
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx) == []
    assert owner.execute(markers).fetchall() == before


def test_webhook_cursor_refuses_stale_epoch_and_unread_sequence(owner, pg_store):
    task = pg_store["service"].write.task
    old = _event(owner, "old")
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx) == [old]
        assert _ack(tx, old) is True
    owner.execute("UPDATE production.control SET event_epoch=gen_random_uuid(), last_sequence=0")
    current = _event(owner, "current")
    _event(owner, "next")
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx, limit=1) == [current]
        assert _ack(tx, old) is False
        assert repo.advance_webhook_cursor(tx, current["event_epoch"], current["stream_sequence"] + 1) is False
    with task("production_webhook_delivery") as tx:
        assert repo.webhook_events(tx, limit=1) == [current]


def test_webhook_authority_tracks_membership_and_account_revocation(owner, pg_store):
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur)
        _seed_role(cur, "hooks", {"production.events__view": 1, "production.gateway__manage": 2})
        uid = _seed_user(cur, "hook-owner", "hooks")
        cur.execute("INSERT INTO production.scope_domain VALUES ('dept','site','project')")
        cur.execute("INSERT INTO production.scope_project_map VALUES (%s,'work','dept','site','project')", (uid,))
        cur.execute("INSERT INTO production.scope_pool_map VALUES (%s,'work','east','east-scope')", (uid,))
        cur.execute("INSERT INTO production.scope_membership VALUES "
                    "(%s,'dept','site','project',''),(%s,'dept','site','project','east-scope')", (uid, uid))
        cur.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")

    def allowed(pool):
        with pg_store["service"].write.task("production_webhook_delivery") as tx:
            return repo.webhook_authorized(tx, uid, "work", pool)

    assert allowed("east") is True
    assert allowed("west") is False
    owner.execute("DELETE FROM production.scope_membership WHERE user_id=%s AND pool_scope='east-scope'", (uid,))
    assert allowed("east") is False
    owner.execute("INSERT INTO production.scope_membership VALUES (%s,'dept','site','project','east-scope')", (uid,))
    assert allowed("east") is True
    owner.execute("UPDATE identity.app_user SET active=false WHERE id=%s", (uid,))
    assert allowed("east") is False


def _meter(owner, project, *, enabled=True, bound=True, start=-7, end=None):
    meter = owner.execute(
        "INSERT INTO production.meter_source(owner_id,project_key,pool_id,name,protocol,endpoint_ref,"
        "unit,counter_width_bits,calibration_revision,read_only_verified,enabled) "
        "VALUES ('operator',%s,'east','meter','fixture_ro',%s,'Wh',32,'cal-1',true,%s) RETURNING meter_id",
        (project, "fixture/" + project, enabled),
    ).fetchone()[0]
    if bound:
        owner.execute(
            "INSERT INTO production.meter_binding(meter_id,owner_id,project_key,target_kind,target_id,"
            "effective_from,effective_to,revision,reviewer_id,site_evidence,retain_until) "
            "VALUES (%s,'operator',%s,'pool','east',now()+make_interval(days=>%s),"
            "now()+make_interval(days=>%s),7,'reviewer','fixture',now()+interval '14 months')",
            (meter, project, start, end),
        )
    return str(meter)


def test_acquisition_only_returns_enabled_currently_bound_meters(owner, pg_store):
    meter = _meter(owner, "work")
    _meter(owner, "disabled", enabled=False)
    _meter(owner, "unbound", bound=False)
    _meter(owner, "expired", end=-1)
    _meter(owner, "future", start=1)
    with pg_store["service"].write.task("production_telemetry_ingest") as tx:
        rows = repo.acquisition_meters(tx)
        assert rows == [dict(meter_id=meter, owner_id="operator", project_key="work", pool_id="east",
                             protocol="fixture_ro", endpoint_ref="fixture/work",
                             calibration_revision="cal-1", binding_revision=7)]
    _meter(owner, "second")
    with pg_store["service"].write.task("production_telemetry_ingest") as tx:
        assert len(repo.acquisition_meters(tx, limit=1)) == 1


def test_rollup_uses_scoped_typed_samples_and_skips_published_period(owner, pg_store):
    task = pg_store["service"].write.task
    at = owner.execute("SELECT date_trunc('hour',now()) - interval '36 hours'").fetchone()[0]
    batch = []
    expected = {}
    for project, base in (("work", 10), ("other", 90)):
        meter = _meter(owner, project)
        expected[project] = (meter, base)
        for seq in (2, 1):
            batch.append(dict(owner_id="operator", project_key=project, pool_id="east", source_kind="meter",
                              source_id=meter, provider="fixture_ro", acquisition_id=str(uuid4()), boot_epoch="boot",
                              source_sequence=seq, sequence_origin="device", time_origin="device",
                              observed_at_utc=(at + timedelta(minutes=seq)).isoformat(), quantity="energy",
                              unit="Wh", counter_wh=base + seq, quality="valid", calibration_revision="cal-1",
                              binding_revision=7))
    with task("production_telemetry_ingest") as tx:
        assert repo.ingest_samples(tx, batch)["inserted"] == 4
    with task("production_analytics_rollup") as tx:
        rows = repo.rollup_inputs(tx, limit=1)
        assert len(rows) == 1
        inputs = dict(rows[0])
        project = inputs["project_key"]
        meter_id, base = expected[project]
        assert inputs["owner_id"] == "operator"
        assert inputs["period_start"] <= at + timedelta(minutes=1) < inputs["period_end"]
        assert inputs["raw_available"] is True
        meter, = inputs.pop("meters")
        assert (meter["meter_id"], meter["owner_id"]) == (meter_id, "operator")
        assert (meter["calibration_revision"], meter["counter_width_bits"]) == ("cal-1", 32)
        samples = meter["samples"]
        assert [s["observed_at_utc"] for s in samples] == [at + timedelta(minutes=i) for i in (1, 2)]
        assert [int(s["counter_wh"]) for s in samples] == [base + 1, base + 2]
        assert all(s["quality"] == "valid" and s["boot_epoch"] == "boot" and s["power_w"] is None
                   for s in samples)
        report = compute_report_rollup(**inputs)
        assert report["metrics"]["cost_status"] == "unavailable"
        assert repo.publish_report(tx, **report)["version"] == 1
    with task("production_analytics_rollup") as tx:
        remaining = repo.rollup_inputs(tx)
        assert len(remaining) == 1
        assert {project, remaining[0]["project_key"]} == set(expected)


def test_shared_meter_is_acquired_once_and_preserves_historical_bindings(owner, pg_store):
    task = pg_store["service"].write.task
    meter = _meter(owner, "shared")
    owner.execute(
        "INSERT INTO production.meter_binding(meter_id,owner_id,project_key,target_kind,target_id,"
        "effective_from,revision,reviewer_id,site_evidence,retain_until) VALUES "
        "(%s,'operator','shared','circuit','line',now()-interval '3 days',8,'reviewer','fixture',"
        "now()+interval '14 months')", (meter,),
    )
    with task("production_telemetry_ingest") as tx:
        row, = repo.acquisition_meters(tx)
        assert row["meter_id"] == meter and row["binding_revision"] is None
    at = owner.execute("SELECT date_trunc('hour',now()) - interval '2 hours'").fetchone()[0]
    owner.execute(
        "INSERT INTO production.tariff_version(owner_id,project_key,name,revision,currency,iana_timezone,"
        "effective_from,schedule,reviewer_id,retain_until) VALUES "
        "('operator','shared','site',1,'USD','America/New_York',now()-interval '3 days',"
        "'{\"rate_per_kwh\":\"0.25\"}','reviewer',now()+interval '14 months')"
    )

    def ingest(seq, wh):
        sample = dict(owner_id="operator", project_key="shared", pool_id="east", source_kind="meter",
                      source_id=meter, provider="fixture_ro", acquisition_id=str(uuid4()), boot_epoch="boot",
                      source_sequence=seq + 10, sequence_origin="device", time_origin="device",
                      observed_at_utc=(at + timedelta(minutes=seq)).isoformat(), quantity="energy_wh",
                      unit="Wh", counter_wh=wh, quality="valid", calibration_revision="cal-1",
                      binding_revision=None)
        with task("production_telemetry_ingest") as tx:
            assert repo.ingest_samples(tx, [sample])["inserted"] == 1

    ingest(1, 50)
    ingest(6, 150)
    with task("production_analytics_rollup") as tx:
        inputs, = repo.rollup_inputs(tx)
        assert inputs["period_start"] == at and inputs["period_end"] == at + timedelta(hours=1)
        assert (inputs["report_kind"], inputs["iana_timezone"]) == ("production_summary", "UTC")
        source, = inputs.pop("meters")
        assert [b["revision"] for b in source["bindings"]] == [7, 8]
        assert all(b["effective_from"] <= at for b in source["bindings"])
        tariff, = source["tariffs"]
        assert (tariff["iana_timezone"], tariff["rate_per_kwh"]) == ("America/New_York", "0.25")
        assert [int(s["counter_wh"]) for s in source["samples"]] == [50, 150]
        prior = repo.publish_report(tx, **compute_report_rollup(**inputs))
    with task("production_analytics_rollup") as tx:
        assert repo.rollup_inputs(tx) == []
    ingest(11, 175)
    with task("production_analytics_rollup") as tx:
        inputs, = repo.rollup_inputs(tx)
        assert inputs["prior_rollup"]["rollup_id"] == prior["rollup_id"]
        assert inputs["prior_rollup"]["status"] == "provisional"
        assert len(inputs["meters"][0]["samples"]) == 3
    # Only the nearest reading on either side belongs in the clipping input.
    for minute in (-6, -1, 61, 66):
        ingest(minute, 1000 + minute)
    with task("production_analytics_rollup") as tx:
        hour, = [r for r in repo.rollup_inputs(tx) if r["period_start"] == at]
        samples = hour["meters"][0]["samples"]
        assert [s["observed_at_utc"] for s in samples] == [
            at + timedelta(minutes=n) for n in (-1, 1, 6, 11, 61)
        ]
    # Project-only reporting must not republish readings once pool membership is enforced.
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")
    with task("production_analytics_rollup") as tx:
        assert repo.rollup_inputs(tx) == []


@pytest.mark.parametrize("operation", [
    lambda tx: repo.webhook_events(tx),
    lambda tx: repo.advance_webhook_cursor(tx, str(uuid4()), 1),
    lambda tx: repo.webhook_authorized(tx, "operator", "work", "east"),
    lambda tx: repo.acquisition_meters(tx),
    lambda tx: repo.rollup_inputs(tx),
], ids=["events", "ack", "authorization", "meters", "rollups"])
def test_unrelated_service_task_cannot_use_worker_projections(pg_store, operation):
    with pytest.raises(PermissionDenied):
        with pg_store["service"].write.task("production_maintenance_tick") as tx:
            operation(tx)


def test_worker_roles_have_no_direct_table_access(pg_role_conn):
    import psycopg
    from psycopg import sql

    for role in ("sw_service_r", "sw_service_w"):
        conn = pg_role_conn(role, autocommit=True)
        for table in ("private_event", "private_outbox", "meter_source", "meter_binding", "telemetry_sample"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql.SQL("SELECT * FROM production.{} LIMIT 0").format(sql.Identifier(table)))
