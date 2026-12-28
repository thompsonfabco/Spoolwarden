"""Usage mends of the full review: open deductions are not reported as failed writes (D1), a Klipper printer's waiting
jobs are tried again every round (C4) and a gap in its history is passed on the owner's word (D3), refused jobs can be
marked as seen and go with their printer (C5), a job number Moonraker gives again is another job (D4), and a rollback
names the deductions that wait for an answer (B14)."""
from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import ni6_fakes
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import config, event_sink, inventory_migration, pairing, status, updates
from spoolwarden.api import routes_inventory
from spoolwarden.api.router import mount_routes
from spoolwarden.bridge import registry, settlement, usage, usage_ledger, usage_state
from spoolwarden.bridge.klipper import usage as kusage
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.cli import cmd_inventory, context
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_identity import ObservedSpool
from test_ni6_console import env, fresh  # noqa: F401  (fixture)
from test_updates import Runner, _cfg, key, srv  # noqa: F401  (fixtures)
from test_updates import env as update_env  # noqa: F401  (fixture)
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t03_6 import DATASET, History, _count, _job, _left, _plan, service  # noqa: F401  (fixture)

PRINTER = "ender"       # a Klipper printer of the Hub
START = 1_800_000_000   # when its first job began, unix seconds
REAL_LOAD = registry.load  # the registry as the Hub reads it (the `service` fixture puts an empty one in its place)


def _rows_in_ledger(pg_role_conn, job=None):
    return _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = %s"
                  " AND source_kind = 'moonraker' AND (%s::text IS NULL OR job = %s)", PRINTER, job, job)


def _leave_waiting(monkeypatch, job):
    """The job ends while the inventory is away: the printer waits for a catch-up."""
    with monkeypatch.context() as away:
        away.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
        assert kusage.record(PRINTER, job, None, client=History(job)) is None
    assert kusage.is_waiting(PRINTER)


def _round(monkeypatch, history):
    """One 5-minute round, wired as the Hub wires it, with a Klipper family whose printer has this history."""
    from spoolwarden import __main__ as hub

    monkeypatch.setattr(event_sink, "set_sink", lambda sink: None)
    monkeypatch.setattr(event_sink, "set_weight_hook", lambda hook: None)
    family = KlipperFamily(None)
    family._conns[PRINTER] = SimpleNamespace(client=history, state="connected")
    _, loop = hub.event_parts(None, klipper=family)
    loop._rows = loop.build_wake = None
    loop.tick()


def _api():
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("fkhost", [], etc)
    auth = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    return TestClient(Starlette(routes=mount_routes(routes_inventory.ROUTES)), headers=auth)


# ------------------------------------------------------------------------------------------------------------- D1

def test_an_open_or_repeated_deduction_is_not_reported_as_a_failed_write(env, monkeypatch, tmp_path):  # noqa: F811
    real = inventory_migration.failed_usage
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(inventory_migration, "failed_usage", real)
    ni6_fakes.answers(monkeypatch)
    monkeypatch.setattr(registry, "peek", lambda: {"P": SimpleNamespace(name="P1S")})
    entries = [{"job": "lost-answer", "grams": 3.0, "at": "2026-12-20T10:00:00Z", "error": "deduction_uncertain"},
               {"job": "twice", "grams": None, "at": "2026-12-20T10:01:00Z", "error": "print_repeated"},
               {"job": "twice-too", "grams": 2.0, "at": "2026-12-20T10:02:00Z", "error": "settlement_failed",
                "why": "print_repeated"},
               {"job": "broke", "grams": 4.0, "at": "2026-12-20T10:03:00Z", "error": "settlement_failed"}]
    monkeypatch.setattr(usage, "entries", lambda serial, days, **kw: entries)
    rows = {r.key: r for r in status.inventory_rows(config.load(), frozenset({"server"}))}
    failed, unconfirmed = rows["hub.failed-usage"], rows["hub.open-usage"]
    assert failed.text.startswith("1 ") and "4 g" in rows["hub.failed-usage.0"].text and "hub.failed-usage.1" not in rows
    assert unconfirmed.text.startswith("1 ") and "3 g" in rows["hub.open-usage.0"].text
    assert "do not add" in unconfirmed.fix


# ------------------------------------------------------------------------------------------------------------- C4

def test_the_five_minute_round_records_a_waiting_printers_jobs(service, pg_role_conn, monkeypatch):  # noqa: F811
    first, second = _job("7", START), _job("8", START + 100)
    kusage.record(PRINTER, first, None, client=History(first))
    _leave_waiting(monkeypatch, second)
    for _ in range(2):
        _round(monkeypatch, History(first, second))
    assert _rows_in_ledger(pg_role_conn, "8") == 1 and not kusage.is_waiting(PRINTER)
    assert _left(service) == 100        # Moonraker took the filament off; recording takes nothing


# ------------------------------------------------------------------------------------------------------------- D3

@pytest.mark.parametrize("recorded_before", [True, False])
def test_a_gap_is_passed_only_on_the_owners_word(service, pg_role_conn, monkeypatch, recorded_before):  # noqa: F811
    if recorded_before:
        first = _job("7", START)
        kusage.record(PRINTER, first, None, client=History(first))
    _leave_waiting(monkeypatch, _job("8", START + 100))
    later = History(_job("30", START + 3000), _job("31", START + 3100))      # Moonraker dropped what came before
    before = _rows_in_ledger(pg_role_conn)
    _round(monkeypatch, later)
    assert kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn) == before
    assert [r.action for r in status.klipper_usage_rows()] == ["klipper_jobs_go_on"]
    answer = _api().post("/api/inventory/klipper-jobs/go-on", json={})
    assert answer.status_code == 200 and answer.json() == {"printers": 1}
    for _ in range(2):
        _round(monkeypatch, later)
    assert _rows_in_ledger(pg_role_conn) == before + 2 and not kusage.is_waiting(PRINTER)
    assert _left(service) == 100
    _leave_waiting(monkeypatch, _job("40", START + 4000))       # the word was for that gap only
    _round(monkeypatch, History(_job("50", START + 5000)))
    assert kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn, "50") == 0


def test_an_accepted_gap_with_an_empty_history_ends_the_waiting(service, pg_role_conn, monkeypatch):  # noqa: F811
    _leave_waiting(monkeypatch, _job("8", START))
    assert _api().post("/api/inventory/klipper-jobs/go-on", json={}).status_code == 200
    _round(monkeypatch, History())
    assert not kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn) == 0

def test_the_command_line_accepts_the_gap_through_the_running_hub(service, monkeypatch, capsys):  # noqa: F811
    _leave_waiting(monkeypatch, _job("8", START))
    client = _api()
    monkeypatch.setattr(context, "_server_api", lambda: SimpleNamespace(post=lambda path, body: client.post(path, json=body).json()))
    monkeypatch.setattr(context, "_hub_audit", lambda what: None)
    assert cmd_inventory.cmd_klipper_jobs_go_on() == 0
    assert "Moonraker still holds" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------------------- C5

def test_refused_jobs_are_marked_as_seen(service, monkeypatch):  # noqa: F811
    monkeypatch.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("no", status=400)))
    kusage.record(PRINTER, _job("7", START), None, client=History())
    kusage.record(PRINTER, {**_job("8", START), "job_id": ""}, None, client=History())
    assert kusage.counts() == (1, 1, 0)
    assert [r.action for r in status.klipper_usage_rows()] == ["klipper_jobs_seen", "klipper_jobs_seen"]
    answer = _api().post("/api/inventory/klipper-jobs/seen", json={})
    assert answer.status_code == 200 and answer.json() == {"jobs": 2}
    assert kusage.counts() == (0, 0, 0) and list(status.klipper_usage_rows()) == []


def test_a_removed_printers_rows_go_with_it(service, monkeypatch):  # noqa: F811
    printer = registry.add_klipper("Ender", "192.0.2.7")
    kusage.record(printer.serial, {**_job("8", START), "job_id": ""}, None, client=History())
    _leave_waiting_of(monkeypatch, printer.serial)
    assert kusage.counts() == (1, 0, 1)
    assert registry.remove(printer.serial)
    assert kusage.counts() == (0, 0, 0)


def _leave_waiting_of(monkeypatch, pid):
    job = _job("9", START + 100)
    with monkeypatch.context() as away:
        away.setattr(kusage, "_send", lambda p, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
        kusage.record(pid, job, None, client=History(job))


def test_the_round_drops_the_rows_of_a_printer_the_command_line_removed(service, monkeypatch):  # noqa: F811
    _leave_waiting_of(monkeypatch, "gone")      # no registry entry and no connection: removed by another process
    kusage.record("gone", {**_job("8", START), "job_id": ""}, None, client=History())
    assert kusage.counts() == (1, 0, 1)
    _round(monkeypatch, History())
    assert kusage.counts() == (0, 0, 0)


def test_the_command_line_marks_the_counted_jobs_as_seen(service, monkeypatch, capsys):  # noqa: F811
    kusage.record(PRINTER, {**_job("8", START), "job_id": ""}, None, client=History())
    client = _api()
    monkeypatch.setattr(context, "_server_api", lambda: SimpleNamespace(post=lambda path, body: client.post(path, json=body).json()))
    monkeypatch.setattr(context, "_hub_audit", lambda what: None)
    assert cmd_inventory.cmd_klipper_jobs_seen() == 0
    assert "Marked as seen" in capsys.readouterr().out and kusage.counts() == (0, 0, 0)


def test_the_checks_page_has_the_buttons():
    from pathlib import Path

    source = (Path(status.__file__).parent / "setup_static" / "setup_overview.js").read_text(encoding="utf-8")
    assert '"inventory/klipper-jobs/go-on"' in source and '"inventory/klipper-jobs/seen"' in source


# ------------------------------------------------------------------------------------------------------------- D4

def test_a_job_number_given_again_is_another_job_in_the_ledger(service, pg_role_conn, monkeypatch):  # noqa: F811
    old, new = _job("1", START), _job("1", START + 5000)
    for job in (old, new, new, old):
        kusage.record(PRINTER, job, None, client=History(job))
    assert _rows_in_ledger(pg_role_conn, "1") == 2
    follower = _job("2", START + 5100)
    _leave_waiting(monkeypatch, follower)
    _round(monkeypatch, History(new, follower))          # the marker is the new job 1
    assert _rows_in_ledger(pg_role_conn, "2") == 1 and not kusage.is_waiting(PRINTER)
    assert _left(service) == 100


def test_a_new_job_with_the_markers_number_is_not_the_marker(service, pg_role_conn, monkeypatch):  # noqa: F811
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    _leave_waiting(monkeypatch, _job("8", START + 100))
    assert kusage.catch_up(PRINTER, History(_job("7", START + 9000))) is False
    assert kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn) == 1


def test_a_job_number_given_again_is_another_job_in_files_mode():
    now = time.time()
    old, new = _job("1", now - 5000), _job("1", now - 1000)
    for job in (old, new, new, old):
        kusage.record(PRINTER, job, None)
    assert [e["started"] for e in kusage.entries(PRINTER, 2)] == [new["start_time"], old["start_time"]]
    assert len({e["id"] for e in kusage.entries(PRINTER, 2)}) == 2


# ------------------------------------------------------------------------------------------------------------- B14

@pytest.mark.parametrize("previous, named", [("0.8.2", True), ("0.9.0", False)])
def test_a_rollback_names_the_deductions_that_wait_for_an_answer(update_env, srv, key, monkeypatch,  # noqa: F811
                                                                 capsys, previous, named):
    srv.add(previous)
    srv.add("0.9.5")
    cfg = _cfg(update_env)
    monkeypatch.setattr(updates, "current_version", lambda: previous)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "0.9.5")
    plan = _plan((3.0, True))
    plan["rows"][0].update(state=settlement.UNCERTAIN, why=settlement.OTHER_SPOOL)
    settlement._save(plan["serial"], plan)
    settlement.finished(plan)
    capsys.readouterr()
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0 and run.installed == [f"spoolwarden-{previous}"]
    out = capsys.readouterr().out
    assert ("P1S" in out and "cube" in out and "3 g" in out) is named


def test_the_release_notes_say_what_going_back_hides():
    from pathlib import Path

    text = (Path(__file__).parents[2] / "release-notes" / "v0.9.0.md").read_text(encoding="utf-8")
    assert "wait for your answer" in text.split("## Going back")[1].split("\n## ")[0]


# ------------------------------------------------------------------------------------------- D3: the database is stopped

@contextlib.contextmanager
def _database_stopped(cluster):
    """The whole database server is away: the ledger and the Hub's own table cannot be read or written."""
    cluster.stop()
    try:
        yield
    finally:
        cluster.start()


def _end_while_stopped(monkeypatch, cluster, job):
    monkeypatch.setattr(kusage.registry, "load", REAL_LOAD)
    with _database_stopped(cluster):
        assert kusage.record(PRINTER, job, 1, client=History(job)) is None
        assert kusage.is_waiting(PRINTER)


def _hub_restarts():
    """What a stop of the Hub loses: all this process knew of the printers' jobs."""
    for held in (kusage._unsaved, kusage._waiting, kusage._unkept, kusage._looked, kusage._from_look):
        held.clear()


class Unreachable:
    """A printer whose history cannot be read now."""

    def history_since(self, since, limit=100):
        raise OSError("away")


def test_go_on_takes_a_printer_that_waits_only_in_memory(service, pg_cluster, pg_role_conn, monkeypatch):  # noqa: F811
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    _end_while_stopped(monkeypatch, pg_cluster, _job("8", START + 100))
    assert kusage.go_on() == 1      # before any round: nothing has written the waiting yet
    _round(monkeypatch, History(_job("30", START + 3000)))      # Moonraker no longer holds jobs 7 and 8
    assert _rows_in_ledger(pg_role_conn, "30") == 1 and not kusage.is_waiting(PRINTER)


def test_a_first_job_missed_while_the_database_was_stopped_is_recorded(service, pg_cluster, pg_role_conn,  # noqa: F811
                                                                       monkeypatch):
    first, second = _job("8", START), _job("9", START + 100)
    _end_while_stopped(monkeypatch, pg_cluster, first)
    _round(monkeypatch, History(first, second))
    assert _rows_in_ledger(pg_role_conn, "8") == 1 and _rows_in_ledger(pg_role_conn, "9") == 1
    assert not kusage.is_waiting(PRINTER) and _left(service) == 100


def test_the_round_writes_the_waiting_so_a_restart_keeps_it(service, pg_cluster, pg_role_conn, monkeypatch):  # noqa: F811
    first = _job("8", START)
    _end_while_stopped(monkeypatch, pg_cluster, first)
    _round(monkeypatch, Unreachable())
    assert usage_state.klipper_counters()[PRINTER]["start"]["job"] == "8"
    _hub_restarts()
    _round(monkeypatch, History(first))
    assert _rows_in_ledger(pg_role_conn, "8") == 1


@pytest.mark.parametrize("then", ["a job ends", "the round"])
def test_a_job_missed_before_a_restart_is_recorded(service, pg_cluster, pg_role_conn, monkeypatch, then):  # noqa: F811
    first, second, third = _job("7", START), _job("8", START + 100), _job("9", START + 200)
    kusage.record(PRINTER, first, None, client=History(first))
    _end_while_stopped(monkeypatch, pg_cluster, second)
    _hub_restarts()
    if then == "a job ends":
        kusage.record(PRINTER, third, 1, client=History(first, second, third))
        assert usage_ledger.find("k-9")[0]["spool_id"] == 1       # the spool the Hub knew for it, not lost
    else:
        _round(monkeypatch, History(first, second))
    assert _rows_in_ledger(pg_role_conn, "8") == 1 and not kusage.is_waiting(PRINTER)
    assert _left(service) == 100


def test_the_owners_word_ends_a_waiting_with_no_job_to_start_from(service, pg_role_conn, monkeypatch):  # noqa: F811
    usage_state.set_waiting(PRINTER, True)
    assert kusage.go_on() == 1
    _round(monkeypatch, History(_job("1", START)))
    assert not kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn) == 0        # older history is not taken


# ------------------------------------------------------------------- the settings or the history are not what they were

@pytest.mark.parametrize("recorded_before", [True, False])
def test_a_job_on_a_listed_spool_is_recorded_after_the_database_was_stopped(service, pg_cluster, pg_role_conn,  # noqa: F811
                                                                            monkeypatch, recorded_before):
    first, second, third = _job("7", START), _job("8", START + 100), _job("9", START + 200)
    if recorded_before:
        kusage.record(PRINTER, first, None, client=History(first))
    monkeypatch.setattr(kusage.registry, "load", REAL_LOAD)
    history = History(second)
    history.history_last = lambda: history.jobs[-1]
    history.server_config = lambda: {}
    family = KlipperFamily(None)
    family._conns[PRINTER] = SimpleNamespace(client=history, state="connected", lock=threading.Lock(), spool_id=1,
                                             p=SimpleNamespace(host="192.0.2.7"))
    family._spools = (time.monotonic(), [ObservedSpool({"id": 1}, DATASET)])      # the list as cached before
    with _database_stopped(pg_cluster):
        family._record_job_safe(PRINTER)
        assert kusage.is_waiting(PRINTER)
    history.jobs = ([first] if recorded_before else []) + [second]
    _round(monkeypatch, history)
    history.jobs.append(third)
    family._spools = (time.monotonic(), family._spools[1])
    family._record_job_safe(PRINTER)
    assert _rows_in_ledger(pg_role_conn, "8") == 1 and _rows_in_ledger(pg_role_conn, "9") == 1
    assert not kusage.is_waiting(PRINTER) and _left(service) == 100


@pytest.mark.parametrize("then", ["a job ends", "the round"])
def test_a_history_cleared_before_a_start_does_not_hold_up_the_next_job(service, pg_role_conn, monkeypatch,  # noqa: F811
                                                                        caplog, then):
    first, second = _job("7", START), _job("1", START + 5000)
    kusage.record(PRINTER, first, None, client=History(first))
    _hub_restarts()
    if then == "the round":
        _round(monkeypatch, History())
        assert not kusage.is_waiting(PRINTER)
    assert kusage.record(PRINTER, second, 1, client=History(second))["id"] == "k-1"
    assert _rows_in_ledger(pg_role_conn, "1") == 1 and not kusage.is_waiting(PRINTER)
    assert caplog.text.count("history was cleared; a job that ended while the Hub was away may be missing") == 1


def test_a_missed_job_that_cannot_be_sent_keeps_its_wait(service, pg_role_conn, monkeypatch):  # noqa: F811
    first, second = _job("7", START), _job("8", START + 100)
    kusage.record(PRINTER, first, None, client=History(first))
    _hub_restarts()
    with monkeypatch.context() as away:
        away.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
        assert kusage.record(PRINTER, second, None, client=History(first, second)) is None
    _hub_restarts()
    _round(monkeypatch, History(_job("30", START + 3000)))      # cleared after an outage made it wait: that wait stays
    assert kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn, "30") == 0


def test_the_job_that_ends_after_the_owners_word_with_no_job_to_start_from_is_recorded(service, pg_role_conn):  # noqa: F811
    usage_state.set_waiting(PRINTER, True)
    assert kusage.go_on() == 1
    job = _job("1", START)
    assert kusage.record(PRINTER, job, None, client=History(job))["id"] == "k-1"
    assert _rows_in_ledger(pg_role_conn, "1") == 1 and not kusage.is_waiting(PRINTER)


# ------------------------------------------------------------- the Hub's table cannot be read at the look after a start

CLEARED = "history was cleared; a job that ended while the Hub was away may be missing"  # the look's log line


def test_an_outage_wait_stays_when_the_database_stops_during_the_look(service, pg_cluster, pg_role_conn,  # noqa: F811
                                                                      monkeypatch, caplog):
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    _leave_waiting(monkeypatch, _job("8", START + 100))
    _hub_restarts()
    later, marker = History(_job("30", START + 3000)), usage_ledger.marker

    def then_stops(pid):        # the look reads the last recorded job, and the database stops before the table is read
        found = marker(pid)
        monkeypatch.setattr(usage_ledger, "marker", marker)
        pg_cluster.stop()
        return found

    monkeypatch.setattr(usage_ledger, "marker", then_stops)
    try:
        _round(monkeypatch, later)
    finally:
        pg_cluster.start()
    _round(monkeypatch, later)
    assert kusage.is_waiting(PRINTER) and CLEARED not in caplog.text
    assert kusage.go_on() == 1
    _round(monkeypatch, later)
    assert _rows_in_ledger(pg_role_conn, "30") == 1 and not kusage.is_waiting(PRINTER)


@pytest.mark.parametrize("kept", [True, False])
def test_a_cleared_history_is_judged_only_once_the_table_was_read(service, pg_role_conn, monkeypatch,  # noqa: F811
                                                                  caplog, kept):
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    if kept:
        usage_state.set_waiting(PRINTER, True)
    _hub_restarts()
    later = History(_job("30", START + 3000))
    with monkeypatch.context() as blind:
        blind.setattr(usage_state, "klipper_counters", lambda: (_ for _ in ()).throw(OSError("away")))
        _round(monkeypatch, later)
        assert kusage.is_waiting(PRINTER) and CLEARED not in caplog.text
    _round(monkeypatch, later)
    assert kusage.is_waiting(PRINTER) is kept and caplog.text.count(CLEARED) == (0 if kept else 1)


# ------------------------------------------------------------------- what becomes of a wait that the look after a start made

def _recorded_then_restarted():
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    _hub_restarts()
    return first


def _stays_after_the_history_is_cleared(monkeypatch, pg_role_conn):
    _round(monkeypatch, History(_job("30", START + 3000)))
    assert kusage.is_waiting(PRINTER) and _rows_in_ledger(pg_role_conn, "30") == 0


def test_an_outage_wait_after_the_looks_own_was_settled_stays(service, pg_role_conn, monkeypatch):  # noqa: F811
    first = _recorded_then_restarted()
    _round(monkeypatch, History(first))
    assert not kusage.is_waiting(PRINTER)
    _leave_waiting(monkeypatch, _job("8", START + 100))
    _stays_after_the_history_is_cleared(monkeypatch, pg_role_conn)


def test_a_job_that_ends_while_the_history_cannot_be_read_keeps_its_wait(service, pg_role_conn,  # noqa: F811
                                                                         monkeypatch):
    _recorded_then_restarted()
    assert kusage.record(PRINTER, _job("8", START + 100), None, client=Unreachable()) is None
    _hub_restarts()
    _stays_after_the_history_is_cleared(monkeypatch, pg_role_conn)


def test_a_missed_job_the_round_cannot_send_keeps_its_wait(service, pg_role_conn, monkeypatch):  # noqa: F811
    first = _recorded_then_restarted()
    with monkeypatch.context() as away:
        away.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
        _round(monkeypatch, History(first, _job("8", START + 100)))
    _hub_restarts()
    _stays_after_the_history_is_cleared(monkeypatch, pg_role_conn)


def test_a_forgotten_printers_look_does_not_end_a_later_wait(service, pg_role_conn, monkeypatch):  # noqa: F811
    _recorded_then_restarted()
    _round(monkeypatch, Unreachable())      # the look made the printer wait
    assert kusage.is_waiting(PRINTER)
    kusage.forget(PRINTER)
    usage_state.set_waiting(PRINTER, True)      # a wait kept since
    _stays_after_the_history_is_cleared(monkeypatch, pg_role_conn)


def test_a_caught_up_klipper_job_has_its_price_and_inventory_origin(service, monkeypatch):  # noqa: F811
    first = _job("7", START)
    kusage.record(PRINTER, first, None, client=History(first))
    missed = {**_job("8", START + 100), "auxiliary_data": [{"name": "spool_ids", "value": [1]}]}
    _leave_waiting(monkeypatch, missed)
    spool = ObservedSpool({"id": 1, "price": 25.0, "initial_weight": 1000, "filament": {}}, "hub-inventory")
    monkeypatch.setattr(KlipperFamily, "_spool_list", lambda self: [spool])
    monkeypatch.setattr(KlipperFamily, "reporting_url", lambda self, url=None: "http://hub")
    monkeypatch.setattr(kusage, "spoolman_report", lambda *args: {"match": "same"})
    history = History(first, missed)
    history.server_config = dict
    family = KlipperFamily(None)
    family._conns[PRINTER] = SimpleNamespace(client=history, state="connected", p=SimpleNamespace(host="printer"))
    family.catch_up_waiting()
    entry = next(e for e in kusage.entries(PRINTER, 10_000, evidence=True) if e["job"] == "8")
    assert (entry["price_amount"], entry["inventory_authority"]) == (25.0, "hub-inventory")
