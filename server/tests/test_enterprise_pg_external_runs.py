"""Exercise ordinary production ingest transactions against the migrated database."""
from time import time
from uuid import uuid4

import pytest

from spoolwarden.enterprise.store.repos import production_gateway_status, production_runs
from spoolwarden.plugins.print_management.fleet import Observation


def _profile(owner, printer, operator):
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                  "VALUES (%s,%s,1,1)", (printer, operator))
    # These fixtures replay retained observations from a previously enrolled printer.
    owner.execute("UPDATE production.endpoint_target_revision SET changed_at=now()-interval '1 hour' "
                  "WHERE kind='physical' AND target_id=%s", (printer,))


def _sample(writer, printer, epoch, when, state, *, session="live", collector="process", refs=()):
    observation = Observation("klipper", 1, 1, when, when, "online", state, None, (), session=session)
    with writer.task("production_ingest") as tx:
        enrollment = production_gateway_status.enrollments(tx, [printer]).get(printer, (None,))[0]
        production_runs.record(tx, printer, epoch, collector, observation, list(refs), enrollment)


def test_first_reconnect_restart_replay_and_recovery(pg_store, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    _profile(owner, "printer-A", "owner-A")
    writer = pg_store["service"].write
    with writer.task("production_ingest") as tx:
        (printer, generation, epoch), = production_runs.targets(tx, "")
    assert (printer, generation) == ("printer-A", 1)
    start = int(time()) - 60
    refs = [{"id": "private-meter", "run": "private-job", "at": start + 4}]
    for index, state in enumerate(("printing", "finished", "idle", "printing", "paused", "finished")):
        _sample(writer, printer, epoch, start + index, state, refs=refs)
    _sample(writer, printer, epoch, start + 5, "finished", refs=refs)
    _sample(writer, printer, epoch, start + 7, "printing", session="reconnected", refs=refs)
    _sample(writer, printer, epoch, start + 8, "finished", collector="restarted", refs=refs)
    _sample(writer, printer, uuid4(), start + 9, "printing", refs=refs)
    owner.execute("UPDATE production.control SET recovery_hold=true")
    _sample(writer, printer, epoch, start + 10, "printing", refs=refs)
    with writer.task("production_ingest") as tx:
        assert production_runs.targets(tx, "") == []
    assert owner.execute("SELECT printer_id,last_state,ended_at IS NOT NULL FROM production.external_run").fetchall() == [
        (printer, "finished", True)]
    assert owner.execute("SELECT owner_id,source_id,source_run FROM production.usage_receipt").fetchall() == [
        ("owner-A", "private-meter", "private-job")]
    rows = owner.execute("SELECT e.event_epoch,e.stream_sequence,e.kind,e.owner_id,o.event_id=e.event_id "
                         "FROM production.private_event e JOIN production.private_outbox o USING(event_id) "
                         "ORDER BY e.stream_sequence").fetchall()
    assert rows == [(epoch, seq, kind, "owner-A", True) for seq, kind in enumerate(
        ("attempt.state_changed", "attempt.state_changed", "usage.linked", "attempt.state_changed"), start=1)]


def test_projection_consumers_replay_and_scope(pg_store, pg_role_conn):
    from spoolwarden import alerts_api, config, events, rules
    from spoolwarden.setup_console.history_tab import _export_enterprise_activity

    config.save({"modules": {"enterprise": True}})
    owner = pg_role_conn("sw_owner", autocommit=True)
    writer = pg_store["service"].write
    epoch, = owner.execute("SELECT event_epoch FROM production.control").fetchone()
    when = int(time()) - 30
    for suffix in ("A", "B"):
        printer = "private-printer-" + suffix
        _profile(owner, printer, "private-owner-" + suffix)
        _sample(writer, printer, epoch, when, "idle")
        _sample(writer, printer, epoch, when + 1, "printing",
                refs=[{"id": "private-source-" + suffix, "at": when + 1, "run": "secret-job"}])
    with writer.task("production_ingest") as tx:
        nid = production_runs.publish_health(tx, draining=False)
    with writer.task("production_ingest") as tx:
        assert production_runs.publish_health(tx, draining=False) == nid
    projection, = owner.execute("SELECT projection_id FROM production.health_projection").fetchone()
    kinds = "extension.print_management.service_status"
    page = events.read(since=nid - 1, newest=10)["events"]
    visible, = [entry for entry in page if entry["kind"] == kinds]
    assert visible["data"] == {"state": "available", "reason": "ready", "projection_id": str(projection)}
    reg = rules.build_registry((rules.ActionSpec("fixture.notice"),))
    assert rules.matching((rules.Rule("health", kinds, (), "fixture.notice", enabled=True),), reg, visible)[0].event_id == nid
    with pytest.raises(ValueError, match="operational event"):
        rules.compile_rules((rules.Rule("private", "usage.linked", (), "fixture.notice", enabled=True),), reg)
    alerts = alerts_api.events_answer(since=nid - 1, hub=True)
    exported = _export_enterprise_activity()
    private_rows = owner.execute("SELECT event_id,owner_id,printer_id FROM production.private_event").fetchall()
    assert len(private_rows) == 4
    private = ["private-source-A", "private-source-B", "secret-job", "usage.linked", "attempt.state_changed"]
    private.extend(str(value) for row in private_rows for value in row)
    assert all(secret not in str(page) + str(alerts) + exported for secret in private)


def test_fresh_collector_during_known_run_closes_observation_as_indeterminate(pg_store, pg_role_conn, monkeypatch):
    from types import SimpleNamespace

    from spoolwarden.plugins.print_management import external_runs as ingest

    owner = pg_role_conn("sw_owner", autocommit=True)
    _profile(owner, "printer", "original-owner")
    owner.execute("UPDATE production.printer_profile SET project_id='original-project',pool_id='original-pool'")
    owner.execute("UPDATE production.endpoint_target_revision SET changed_at=now()-interval '1 hour' "
                  "WHERE kind='physical' AND target_id='printer'")
    cfg = {"modules": {"print_management": True}}
    monkeypatch.setattr(ingest.config, "load", lambda: cfg)
    monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **k: cfg)
    monkeypatch.setattr(ingest.store, "get", lambda: pg_store["service"])
    monkeypatch.setattr(ingest.klipper_usage, "entries", lambda *a, **k: [])
    when = int(time()) - 60
    samples = iter(Observation("klipper", 1, i, when+i, when+i, "online", state, None, (), session="live")
                   for i, state in enumerate(("idle", "printing", "printing", "finished", "idle")))
    fleet = SimpleNamespace(observe=lambda pid, generation: next(samples))
    first = ingest.ExternalRuns(fleet)
    first.tick()
    first.tick()
    run, = owner.execute("SELECT run_id FROM production.external_run WHERE ended_at IS NULL").fetchone()
    second = ingest.ExternalRuns(fleet)
    second.tick()
    second.tick()
    second.tick()
    assert first.session != second.session
    assert owner.execute("SELECT run_id,last_state,extract(epoch FROM ended_at)::bigint "
                         "FROM production.external_run").fetchall() == [(run, "indeterminate", when+2)]
    assert owner.execute("SELECT current_run,last_state FROM production.observation_checkpoint").fetchone() == (
        None, "idle")
    events = owner.execute("SELECT payload->>'execution',project_id,pool_id,payload->>'observed_run' "
                           "FROM production.private_event JOIN production.private_outbox USING(event_id) "
                           "ORDER BY stream_sequence").fetchall()
    assert events == [(state, "original-project", "original-pool", str(run)) for state in ("printing", "indeterminate")]


def test_family_free_hub_schedules_only_service_health(pg_store, pg_role_conn, monkeypatch):
    from types import SimpleNamespace

    from spoolwarden import __main__ as hub
    from spoolwarden.plugins.print_management import external_runs as ingest

    cfg = {"modules": {"server": True, "enterprise": True, "print_management": True}}
    monkeypatch.setattr(hub.config, "load", lambda: cfg)
    monkeypatch.setattr(hub, "extra_printer_providers", lambda *args: {})
    monkeypatch.setattr(hub, "serve_options", lambda *args: {})
    monkeypatch.setattr(hub, "serve", lambda *a, **kw: None)
    monkeypatch.setattr(hub, "configured_client", lambda *a, **kw: None)
    monkeypatch.setattr(hub.modules, "enabled", lambda cfg: set(cfg["modules"]))
    monkeypatch.setattr(hub, "create_app", lambda *a, **kw: SimpleNamespace(
        router=SimpleNamespace(), state=SimpleNamespace(ctx=SimpleNamespace(
            printers=object(), telemetry=None, hardware_readers=None, rule_journal=None))))
    wired = {}
    monkeypatch.setattr(hub, "printer_lifespan", lambda manager, **parts: wired.update(parts))
    monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **kw: cfg)
    monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
    monkeypatch.setattr(ingest.store, "get", lambda *args: pg_store["service"])
    monkeypatch.setattr(ingest.production_runs, "targets", lambda *args: pytest.fail("health queried printers"))
    hub.main()
    assert "watcher" not in wired
    wired["loop"].production_health()
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT state,reason,shared_event_id IS NOT NULL FROM production.health_projection").fetchall() == [
        ("available", "ready", True)]


def test_restored_health_mapping_keeps_one_rule_intent(pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch):
    from spoolwarden import config, rule_journal, rules
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    owner.commit()
    _release(owner)
    config.save({"modules": {"enterprise": True}})
    kind = "extension.print_management.service_status"
    actions = rules.build_registry((rules.ActionSpec("fixture.notice"),))
    monkeypatch.setattr(rules, "configured_registry", lambda cfg: actions)
    cfg = {"operational_rules": [{"key": "health", "trigger": kind, "action": "fixture.notice", "enabled": True}]}
    state_path = config.paths().state / "projection-rule-journal.json"
    journal = rule_journal.RuleJournal(path=state_path, config_loader=lambda: cfg)
    assert journal.poll() == 0
    with pg_store["service"].write.task("production_ingest") as tx:
        shared = production_runs.publish_health(tx, draining=False)
    assert journal.poll() == 1
    before = journal.overview()["pending"]
    assert before == [{"rule": "health", "action": "fixture.notice", "event_id": shared, "status": "pending"}]
    owner = pg_role_conn("sw_owner", autocommit=True)
    projection, = owner.execute("SELECT projection_id FROM production.health_projection").fetchone()
    _release(owner)
    dump = tmp_path / "mapped-health.dump"
    _dump(pg_role_conn, dump)
    assert _run(pg_cluster, pg_db, tmp_path, dump, "mapped-health").ok
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT projection_id,shared_event_id FROM production.health_projection").fetchall() == [
        (projection, shared)]
    assert owner.execute("SELECT id FROM audit.event WHERE kind=%s", (kind,)).fetchall() == [(shared,)]
    # A reopened journal consumes the restore marker without planning historical health a second time.
    reopened = rule_journal.RuleJournal(path=state_path, config_loader=lambda: cfg)
    assert reopened.poll() == 0
    assert reopened.overview()["pending"] == before
