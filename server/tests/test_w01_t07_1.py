"""T07-1: activation once, and the record put right after an interrupted commit."""
from __future__ import annotations

import json
import time
import tracemalloc
from dataclasses import replace
from types import SimpleNamespace

import psycopg
import pytest

from spoolwarden import config, datastore_mode as dm
from spoolwarden.enterprise.store import activation, conversion_recovery, event_import
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store.conversion_freeze import FreezeRefused
from spoolwarden.enterprise.store.restore import models
from spoolwarden.events.sqlite_backend import EventStore
from sw_pg import write_database_xml
from test_w01_t06_4 import connection, tree  # noqa: F401 - fixture: the owner's connection

pytestmark = [pytest.mark.skipif(dm.windows(), reason="the Windows Hub has no mode record"),   # Linux only
              pytest.mark.datastore_record]                                                   # its own record

RUN = "2" * 32                  # the run of these tests
CUTOVER = "3" * 32              # its reserved cutover id
TABLE = "production.artifact_blob"       # one table whose rows wait for the activation
ROW = {"digest": "d" * 64, "byte_length": 1, "chunk_count": 1}      # the waiting row


@pytest.fixture
def run(tmp_path, monkeypatch, connection):
    """A sealed run with one waiting row, under a MIGRATING record of its own."""
    record = tmp_path / "authority" / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    dm.forget_cache()
    dm.ensure_folder()
    with dm.record_lock():
        dm.write_record(dm.transition(dm.transition(None, dm.LEGACY_SPLIT), dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT))
    ci.open_run(connection, RUN, CUTOVER, ())
    ci.set_phase(connection, RUN, activation.SEALED_PHASE)
    payload = ci._canonical(ROW)
    connection.execute("INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
                       " VALUES (%s, %s, 'k', 1, %s, %s)", (RUN, TABLE, payload, "0" * 64))
    yield SimpleNamespace(run_id=RUN, cutover_id=CUTOVER, set_phase=lambda phase: None)
    dm.forget_cache()


def count(connection, table: str) -> int:
    return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_activation_happens_once(connection, run):
    (config.paths().etc / "config.json").write_text("{}", encoding="utf-8")
    handover = SimpleNamespace(owner=connection, run=run, seals=())
    activation.activate(handover)
    record = dm.read_mode().record
    cutover, generation = connection.execute("SELECT cutover_id::text, generation FROM sw_meta.datastore_singleton").fetchone()
    assert (record.mode, record.generation, record.cutover_id) == (dm.ENTERPRISE_PG, generation, cutover)
    assert count(connection, TABLE) == 1 and count(connection, "sw_meta.import_pending") == 0
    assert (config.paths().etc / config.SPLIT_MARKER).exists()
    activation.activate(handover)
    assert dm.read_mode().record == record and count(connection, TABLE) == 1
    assert (config.paths().etc / "config.before-conversion.json").exists()
    assert connection.execute("SELECT minimum_release FROM sw_meta.datastore_singleton").fetchone()[0]


def test_an_interrupted_commit_is_finished_from_the_database(connection, run):
    activation.commit(connection, run, ())
    assert dm.read_mode().mode == dm.MIGRATING
    with dm.record_lock():      # what the boot check writes past the point of no return
        dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="migration_interrupted"))
    assert conversion_recovery.stays_frozen(lambda _: (dm.DB_ROW, ""))      # no run file here
    activation.publish(connection)
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    with dm.record_lock():
        dm.write_record(replace(dm.read_mode().record, generation=dm.read_mode().record.generation + 1))
    with pytest.raises(FreezeRefused, match="another installation"):
        activation.publish(connection, run)


def test_a_run_that_is_not_sealed_changes_nothing(connection, run, tmp_path):
    ci.set_phase(connection, RUN, 6)
    with pytest.raises(FreezeRefused):
        activation.commit(connection, run, ())
    ci.set_phase(connection, RUN, activation.SEALED_PHASE)
    missing = ({"path": str(tmp_path / "gone"), "run_id": RUN, "cutover_id": CUTOVER},)
    with pytest.raises(FreezeRefused, match="do not match"):
        activation.commit(connection, run, missing)
    connection.execute("UPDATE sw_meta.migration_run SET seals = %s::jsonb WHERE run_id = %s",
                       (json.dumps(list(missing)), RUN))
    with pytest.raises(FreezeRefused, match="not sealed"):
        activation.commit(connection, run, missing)
    with pytest.raises(FreezeRefused):
        activation.publish(connection, run)
    assert count(connection, "sw_meta.datastore_singleton") == 0 and count(connection, TABLE) == 0
    assert dm.read_mode().mode == dm.MIGRATING


def test_a_failed_transaction_leaves_no_trace_in_the_sources(connection, run, monkeypatch):
    def fail(*_args):
        raise RuntimeError("stopped")

    (config.paths().etc / "config.json").write_text("{}", encoding="utf-8")
    before = sorted(p.name for p in config.paths().etc.iterdir())
    monkeypatch.setattr(activation.intake_state_c, "save", fail)
    with pytest.raises(RuntimeError):
        activation.commit(connection, run, ())
    assert sorted(p.name for p in config.paths().etc.iterdir()) == before
    assert count(connection, "sw_meta.datastore_singleton") == 0 and count(connection, "sw_meta.import_pending") == 1


@pytest.mark.parametrize("found, frozen", [(dm.DB_ROW, True), (dm.DB_NO_ROW, False), (dm.DB_NO_ANSWER, None)])
def test_the_boot_check_without_a_run_file(connection, run, found, frozen):
    assert conversion_recovery.stays_frozen(lambda _: (found, "")) is frozen
    assert dm.check_start(probe=lambda _: (found, ""))[0] == 0
    after = {True: dm.RECOVERY_REQUIRED, False: dm.LEGACY_SPLIT, None: dm.MIGRATING}[frozen]
    assert dm.read_mode().mode == after


@pytest.mark.parametrize("interrupted", [False, True], ids=["running", "interrupted"])
def test_no_setting_is_saved_while_the_move_is_unfinished(run, interrupted):
    if interrupted:
        with dm.record_lock():
            dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="migration_interrupted"))
    before = tree(config.paths().etc)
    with pytest.raises(dm.DatastoreRefused):
        config.save(json.loads(json.dumps(config.DEFAULTS)))
    assert tree(config.paths().etc) == before


def test_the_waiting_rows_are_not_all_held_in_memory(connection, run):
    payload = ci._canonical(ROW) + " " * 1_000_000      # a megabyte a row, as a print file's chunk has
    with connection.cursor() as cur:
        for seq in range(2, 130):
            cur.execute("INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
                        " VALUES (%s, %s, %s, %s, %s, %s)", (RUN, TABLE, f"k{seq}", seq, payload, "0" * 64))
    tracemalloc.start()
    try:
        with connection.transaction(), connection.cursor() as cur:
            activation._release_waiting(cur, RUN)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert count(connection, TABLE) == 1
    assert peak < 48_000_000, peak     # all 129 MB at once, or two batches of 16 MB


def test_verify_asks_the_database_it_is_bound_to(connection, run, pg_db, pg_cluster):
    (config.paths().etc / "config.json").write_text("{}", encoding="utf-8")
    activation.activate(SimpleNamespace(owner=connection, run=run, seals=()))
    write_database_xml(config.paths().etc, pg_cluster, pg_db)
    ok, lines = dm.verify()
    assert ok and "database: it answers and is the one this Hub is bound to" in lines, lines
    record = dm.read_mode().record
    for change, said in (({"cutover_id": "4" * 32}, "database: it is not the one this Hub is bound to"),
                         ({"epoch": record.epoch + 1}, "database: it is older than the one this Hub last used")):
        with dm.record_lock():
            dm.write_record(replace(record, **change))
        ok, lines = dm.verify()
        assert not ok and said in lines and any(line.startswith("fix: ") for line in lines), lines


@pytest.mark.parametrize("switch_on", [False, True], ids=["move", "switch on"])
def test_a_long_scan_in_a_transaction_keeps_the_owners_session(connection, run, pg_db, pg_cluster, monkeypatch,
                                                              tmp_path, switch_on):
    """The owner role's idle limit is 60 s; here it is half a second, and the scan takes three times that."""
    def short(conninfo, **kwargs):
        found = psycopg.connect(conninfo, **kwargs)
        found.execute("SET idle_in_transaction_session_timeout = '500ms'")
        return found

    monkeypatch.setattr(models, "_connect", short)
    monkeypatch.setattr(models, "_build_conninfo_for_role", lambda role: (
        pg_cluster.conninfo(dbname=pg_db, user=f"sw_{role}"), None))
    if switch_on:
        real = event_import._verify_file_events

        def slow(*args):
            time.sleep(1.5)
            return real(*args)

        monkeypatch.setattr(event_import, "_verify_file_events", slow)
        connection.execute("SET idle_in_transaction_session_timeout = '500ms'")
        with dm.record_lock():      # a switch on runs with both stores allowed, not during a move
            dm.write_record(dm.transition(dm.read_mode().record, dm.LEGACY_SPLIT))
        EventStore(tmp_path / "events").write("device.paired", {"type": "hub", "id": "x"}, {"type": "hub"},
                                              {"kind": "phone"})
        assert event_import.import_from_files(connection, events_dir=tmp_path / "events") == 1
        return
    with conversion_recovery._connections() as (owner, _helper), owner.transaction():
        time.sleep(1.5)         # conversion_validate and conversion_import read the files between two statements
        assert owner.execute("SELECT 1").fetchone() == (1,)
