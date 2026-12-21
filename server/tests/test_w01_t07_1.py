"""T07-1: activation once, and the record put right after an interrupted commit."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm
from spoolwarden.enterprise.store import activation
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store.conversion_freeze import FreezeRefused
from test_w01_t06_4 import connection  # noqa: F401 - fixture: the owner's connection

pytestmark = pytest.mark.skipif(dm.windows(), reason="the Windows Hub has no mode record")  # Linux only

RUN = "2" * 32                  # the run of these tests
CUTOVER = "3" * 32              # its reserved cutover id
TABLE = "production.blob"       # one table whose rows wait for the activation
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
    handover = SimpleNamespace(owner=connection, run=run, seals=())
    activation.activate(handover)
    record = dm.read_mode().record
    cutover, generation = connection.execute("SELECT cutover_id::text, generation FROM sw_meta.datastore_singleton").fetchone()
    assert (record.mode, record.generation, record.cutover_id) == (dm.ENTERPRISE_PG, generation, cutover)
    assert count(connection, TABLE) == 1 and count(connection, "sw_meta.import_pending") == 0
    assert (config.paths().etc / config.SPLIT_MARKER).exists()
    activation.activate(handover)
    assert dm.read_mode().record == record and count(connection, TABLE) == 1


def test_an_interrupted_commit_is_finished_from_the_database(connection, run):
    activation.commit(connection, run, ())
    assert dm.read_mode().mode == dm.MIGRATING
    with dm.record_lock():      # what the boot check writes past the point of no return
        dm.write_record(dm.transition(dm.read_mode().record, dm.RECOVERY_REQUIRED, reason="migration_interrupted"))
    activation.publish(connection, run)
    assert dm.read_mode().mode == dm.ENTERPRISE_PG


def test_a_run_that_is_not_sealed_changes_nothing(connection, run, tmp_path):
    ci.set_phase(connection, RUN, 6)
    with pytest.raises(FreezeRefused):
        activation.commit(connection, run, ())
    ci.set_phase(connection, RUN, activation.SEALED_PHASE)
    missing = ({"path": str(tmp_path / "gone"), "run_id": RUN, "cutover_id": CUTOVER},)
    with pytest.raises(FreezeRefused, match="not sealed"):
        activation.commit(connection, run, missing)
    with pytest.raises(FreezeRefused):
        activation.publish(connection, run)
    assert count(connection, "sw_meta.datastore_singleton") == 0 and count(connection, TABLE) == 0
    assert dm.read_mode().mode == dm.MIGRATING
