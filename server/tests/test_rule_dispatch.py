"""The 5-minute round dispatches planned rule actions (OD-21): once, with present authority, never after a restore."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest
import sw_pg

from spoolwarden import config, datastore_mode, demo, events, rule_execution, rule_journal, rules, watch
from spoolwarden.enterprise.store.restore import pg_dump_restore, steps as restore_steps
from spoolwarden.plugins.print_management import assignment_rules, service
from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy
from test_print_management_stage5_automation_work_orders import _pg_setup_env

PRINTER = {"type": "printer", "id": "p-3", "name": "Workshop X1"}  # subject of the test events
HUB = {"type": "hub"}  # actor of the test events
CURSOR = "recompute:s-1"  # the outbox cursor the recompute effect moves


def _rule(key="failure", action="print_management.request_recompute", **changes):
    return {"key": key, "trigger": "print.failed", "action": action, "arguments": {"scope": "s-1"},
            "enabled": True, **changes}


def _save(rules_list=None, **options):
    """Change the saved rules or print management options, keeping the local approval in step."""
    cfg = config.load()
    if rules_list is not None:
        cfg["operational_rules"] = rules_list
    cfg["print_management"] = {**cfg["print_management"], **options}
    config.save(cfg)
    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))


def _loop(monkeypatch):
    monkeypatch.setattr(watch, "check_disk", Mock())
    loop = watch.Loop(sink=Mock(), devices=lambda: [])
    for method in ("_check_devices", "_check_humidity", "_prune"):
        monkeypatch.setattr(loop, method, Mock())
    loop.rule_journal = rule_journal.RuleJournal()
    loop.maintenance = Mock()
    return loop


@pytest.fixture
def hub(request, moved_pg, pg_role_conn, tmp_path, monkeypatch):  # noqa: F811
    profile = getattr(request, "param", "full_production")
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch, profile=profile)
    _save([_rule()])
    loop = _loop(monkeypatch)
    loop.tick()  # the journal starts at the present event head
    return SimpleNamespace(owner=owner, loop=loop)


def _fail(**kw):
    return events.store().write("print.failed", PRINTER, HUB, {"reason": "unknown"}, **kw)["id"]


def _queue(loop):
    return [(row["event_id"], row["status"]) for row in loop.rule_journal.overview()["pending"]]


def _audit_rows(owner):
    return [reason for reason, in owner.execute(
        "SELECT payload->>'reason' FROM production.private_event WHERE source='schedule_recompute' "
        "ORDER BY occurred_at").fetchall()]


def _effect(owner):
    row = owner.execute("SELECT last_stream_sequence FROM production.assignment_outbox_cursor WHERE cursor_name=%s",
                        (CURSOR,)).fetchone()
    return row and row[0]


def test_pg_a_planned_action_runs_once_end_to_end(hub):
    event = _fail()
    hub.loop.tick()
    hub.loop.tick()
    assert _effect(hub.owner) == event
    assert _audit_rows(hub.owner) == ["rule_recompute:claimed", "rule_recompute:completed"]
    assert _queue(hub.loop) == []
    hub.loop.tick()
    hub.loop.tick()
    assert _effect(hub.owner) == event
    assert _audit_rows(hub.owner) == ["rule_recompute:claimed", "rule_recompute:completed"]


@pytest.mark.parametrize("change", ["off", "changed", "removed", "old"])
def test_pg_an_action_without_present_authority_is_denied(hub, change):
    at = datetime.now(timezone.utc) - timedelta(hours=2) if change == "old" else None
    event = _fail(now=at)
    assert hub.loop.rule_journal.poll() == 1
    if change == "off":
        _save([_rule(enabled=False)])
    elif change == "changed":
        _save([_rule(arguments={"scope": "s-2"})])
    elif change == "removed":
        _save([])
    hub.loop.tick()
    hub.loop.tick()
    assert _queue(hub.loop) == [(event, "denied")]
    assert _effect(hub.owner) is None
    assert _audit_rows(hub.owner) == ["rule_recompute:denied"]


@pytest.mark.parametrize("hub", ["manual_core"], indirect=True)
def test_pg_an_action_whose_capability_is_not_in_the_profile_is_denied(hub):
    event = _fail()
    hub.loop.tick()
    hub.loop.tick()
    assert _queue(hub.loop) == [(event, "denied")]
    assert _audit_rows(hub.owner) == ["rule_recompute:denied"] and _effect(hub.owner) is None


@pytest.mark.parametrize("ending", ["ends", "hour"])
@pytest.mark.parametrize("block", ["draining", "busy"])
def test_pg_a_capability_that_cannot_be_used_now_waits(hub, monkeypatch, block, ending):
    event = _fail()
    assert hub.loop.rule_journal.poll() == 1
    with monkeypatch.context() as away:
        if block == "draining":
            _save(draining=True)
        else:
            away.setattr(service, "require_capability", Mock(side_effect=service._module_busy()))
        hub.loop.tick()
        hub.loop.tick()
        assert _queue(hub.loop) == [(event, "pending")]
        assert _audit_rows(hub.owner) == [] and _effect(hub.owner) is None
        if ending == "hour":
            away.setattr(rule_execution, "MAX_AGE", 0.0)
            hub.loop.tick()
            assert _queue(hub.loop) == [(event, "denied")]
            assert _audit_rows(hub.owner) == ["rule_recompute:denied"] and _effect(hub.owner) is None
            return
    if block == "draining":
        # Ending a drain has its own conditions (closed intake); they are not what this test is about.
        monkeypatch.setattr(service, "validate_transition", lambda *args, **kwargs: None)
        _save(draining=False)
    hub.loop.tick()
    assert _queue(hub.loop) == [] and _effect(hub.owner) == event


def test_pg_a_failed_effect_is_never_repeated_and_ends_the_round(hub, monkeypatch):
    effect = Mock(side_effect=[RuntimeError("boom"), {"outcome": "ok"}])
    monkeypatch.setattr(assignment_rules, "execute_request_recompute", effect)
    first, second = _fail(), _fail()
    hub.loop.tick()
    assert effect.call_count == 1 and hub.loop.maintenance.tick.call_count == 2
    assert _queue(hub.loop) == [(first, "claimed"), (second, "pending")]
    hub.loop.tick()
    hub.loop.tick()
    assert effect.call_count == 2 and _queue(hub.loop) == [(first, "claimed")]
    assert _audit_rows(hub.owner) == ["rule_recompute:claimed", "rule_recompute:uncertain",
                                      "rule_recompute:claimed", "rule_recompute:completed"]


@pytest.mark.parametrize("outcome", ["invalid", "no_epoch"])
def test_pg_an_effect_that_did_nothing_is_not_completed(hub, monkeypatch, outcome):
    monkeypatch.setattr(assignment_rules, "execute_request_recompute", Mock(return_value={"outcome": outcome}))
    event = _fail()
    hub.loop.tick()
    assert _queue(hub.loop) == [(event, "claimed")]
    assert _audit_rows(hub.owner) == ["rule_recompute:claimed", "rule_recompute:uncertain"]


@pytest.mark.parametrize("claimed", [0, 3])
def test_a_full_journal_of_old_rows_drains_and_keeps_bounded_evidence(tmp_path, monkeypatch, claimed):
    actions = rules.build_registry((rules.ActionSpec("fixture.notice"),))
    monkeypatch.setattr(rules, "configured_registry", lambda cfg: actions)
    ran = []
    executor = rule_execution.ActionExecutor("fixture.notice", lambda intent, caller: True,
                                             lambda intent: ran.append(intent.event_id),
                                             lambda intent, status, caller: True)
    registry = rule_execution.ContributionRegistry()
    registry.register(executor.key, executor)
    registry.seal()
    monkeypatch.setattr(rule_execution, "configured_registry", lambda cfg: registry)
    cfg = {"operational_rules": [{"key": "failure", "trigger": "print.failed", "action": "fixture.notice",
                                  "enabled": True}]}
    old = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    kept = {eid: {"id": eid, "kind": "print.failed", "at": old} for eid in range(1, 1001)}
    head = [0]
    store = SimpleNamespace(
        last_id=lambda: head[0], oldest=lambda: 1, get=kept.get,
        read=lambda cursor, limit: {"next": min(head[0], cursor + limit),
                                    "events": [kept[i] for i in range(cursor + 1, min(head[0], cursor + limit) + 1)]})
    path = tmp_path / "rules.json"
    journal = rule_journal.RuleJournal(path=path, store=store, config_loader=lambda: cfg)
    assert journal.poll() == 0
    head[0] = 1000
    for _ in range(10):
        journal.poll()
    assert len(journal.overview()["pending"]) == 1000
    state = journal._load(path, head[0])
    for row in state["pending"][:claimed]:
        row["status"] = "claimed"
    journal._save(path, state)
    for _ in range(10):
        journal.poll()
        rule_execution.dispatch(journal)
    statuses = [row["status"] for row in journal.overview()["pending"]]
    assert statuses == ["claimed"] * claimed + ["denied"] * 200 and ran == []
    head[0] = 1001
    kept[1001] = {"id": 1001, "kind": "print.failed", "at": datetime.now(timezone.utc).isoformat()}
    assert journal.poll() == 1
    assert rule_execution.dispatch(journal) == 1 and ran == [1001]


RECOMPUTE = "print_management.recompute_schedule"  # the schedule action
RAN = [f"{RECOMPUTE}:claimed", f"wakeup:{RECOMPUTE}", f"{RECOMPUTE}:completed"]  # one run's audit rows


def test_pg_a_recompute_schedule_rule_runs_with_nobody_signed_in(hub):
    _save([_rule(action=RECOMPUTE)])
    _fail()
    hub.loop.tick()
    hub.loop.tick()
    assert _queue(hub.loop) == []
    assert sorted(_audit_rows(hub.owner)) == sorted(RAN)


def test_pg_one_run_a_round_stands_for_the_other_events_of_a_rule_and_scope(hub):
    _save([_rule(action=RECOMPUTE)])
    for _ in range(3):
        _fail()
    hub.loop.tick()
    assert _queue(hub.loop) == []
    assert sorted(_audit_rows(hub.owner)) == sorted(RAN)
    _fail()
    hub.loop.tick()
    assert sorted(_audit_rows(hub.owner)) == sorted(RAN * 2)


@pytest.mark.parametrize("block", ["draining", "busy"])
def test_pg_a_recompute_schedule_waits_while_no_capability_can_be_used(hub, monkeypatch, block):
    _save([_rule(action=RECOMPUTE)])
    event = _fail()
    assert hub.loop.rule_journal.poll() == 1
    with monkeypatch.context() as away:
        if block == "draining":
            _save(draining=True)
        else:
            away.setattr(service, "require_capability", Mock(side_effect=service._module_busy()))
        hub.loop.tick()
        assert _queue(hub.loop) == [(event, "pending")] and _audit_rows(hub.owner) == []


@pytest.mark.parametrize("hub", ["manual_core"], indirect=True)
def test_pg_a_recompute_schedule_without_a_capability_is_denied(hub):
    _save([_rule(action=RECOMPUTE)])
    event = _fail()
    hub.loop.tick()
    assert _queue(hub.loop) == [(event, "denied")]
    assert _audit_rows(hub.owner) == [f"{RECOMPUTE}:denied"]


def test_pg_a_scope_the_audit_cannot_hold_is_denied(hub):
    _save([_rule(action=RECOMPUTE, arguments={"scope": "x" * 161})])
    event = _fail()
    hub.loop.tick()
    assert _queue(hub.loop) == [(event, "denied")]
    assert _audit_rows(hub.owner) == [f"{RECOMPUTE}:denied"]


def test_pg_a_restore_never_runs_what_was_planned(hub, pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    sw_pg.write_database_xml(config.paths().etc, pg_cluster, pg_db)  # the dump raises the dataset epoch through it
    planned = [_fail(), _fail(), _fail()]
    assert hub.loop.rule_journal.poll() == 3
    for status, event in zip(("claimed", "denied"), planned[1:]):
        hub.owner.execute("UPDATE ops.rule_intent SET status=%s WHERE event_id=%s", (status, event))
    _seed_policy(hub.owner)
    _release(hub.owner)
    dump = tmp_path / "rules.dump"
    _dump(pg_role_conn, dump)
    # The ordinary restore is still refused on a moved database (D823); the rules it applies are what is tested here.
    monkeypatch.setattr(restore_steps, "destination_refusal", lambda **kwargs: "")
    monkeypatch.setattr(restore_steps, "_guard_restore_transaction", lambda cur: None)
    monkeypatch.setattr(pg_dump_restore, "refuse_bound_archive", lambda rows: None)
    monkeypatch.setattr(restore_steps, "refuse_bound_archive", lambda rows: None)
    assert _run(pg_cluster, pg_db, tmp_path, dump, "rules").ok
    record = datastore_mode.parse(datastore_mode.record_path().read_bytes())
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as server:
        # A moved Hub's restore rebinds the database to this host's record; the ordinary way used here does not.
        server.execute("UPDATE sw_meta.datastore_singleton SET generation=%s, epoch=%s",
                       (record.generation, record.epoch))
    owner = pg_role_conn("sw_owner", autocommit=True)
    loop = _loop(monkeypatch)
    loop.tick()
    loop.tick()
    assert _queue(loop) == [(planned[0], "denied"), (planned[1], "claimed"), (planned[2], "denied")]
    assert _effect(owner) is None and _audit_rows(owner) == []
    after = _fail()
    loop.tick()
    assert _effect(owner) == after
    assert _audit_rows(owner) == ["rule_recompute:claimed", "rule_recompute:completed"]


@pytest.mark.parametrize("why", ["demo", "no rules"])
def test_pg_a_hub_without_rules_or_in_demo_leaves_no_trace(moved_pg, pg_role_conn, tmp_path, monkeypatch,  # noqa: F811
                                                           why):
    owner, _epoch = _pg_setup_env(pg_role_conn, tmp_path, monkeypatch)
    if why == "demo":
        _save([_rule()])
    loop = _loop(monkeypatch)
    if why == "no rules":
        loop.tick()
    _fail()
    if why == "demo":
        monkeypatch.setattr(demo, "is_on", lambda: True)
        loop.tick()
    loop.tick()
    assert owner.execute("SELECT (SELECT count(*) FROM ops.rule_cursor), "
                         "(SELECT count(*) FROM ops.rule_intent)").fetchone() == (0, 0)
    assert _audit_rows(owner) == [] and _effect(owner) is None
    assert not (config.paths().state / rule_journal.FILE).exists()
