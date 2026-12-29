"""E.11: the move to PostgreSQL of a Hub whose Enterprise was switched off, so whose database trail is shut. The move
opens the trail with its cutover and not before: every event once, and shut again after a move that fails or is
abandoned.

Real code and a real PostgreSQL: the switch off's carry, `datastore migrate` with its resume and abandon, the audit
spool; the stand-ins are test_w01_e11_handover's and the services' stops."""
import psycopg
import pytest
from test_w01_e11_handover import _off, connection, hub, kit, no_late_note  # noqa: F401 - fixtures
from test_w01_e11_switch_on import shut, verified
from test_w01_t06_3 import Units, posix_only

from spoolwarden import config, datastore_mode as dm, hostlayout, inventory_database
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import activation, audit_spool, conversion_preflight as preflight
from spoolwarden.enterprise.store import conversion_recovery as recovery

pytestmark = posix_only    # the move runs on Linux only

MARKS = ["on-1", "off-1", "off-2", "waiting", "after"]    # every event of a run that can be told from the others


def _dump(path, *, holder):
    """The database copy of the snapshot, which is not this test's subject."""
    path.write_bytes(b"d")


class Move:
    """`datastore migrate` and its ways on, on the kit's Hub."""

    def __init__(self, live, tmp_path):
        self.live = live                                    # the source folders
        self.chained: set = set()                           # the hashes of the event files before the move seals them
        self.work = tmp_path / "work"                       # where the validation copies to
        units = Units(hostlayout.HUB_UNIT)                  # the services the move stops
        self.services = {"run": units.run, "is_active": units.active}
        self.freeze = {**self.services, "proc_root": tmp_path / "none", "dump": _dump}

    def start(self):
        recovery.start(self.live, accept=lambda report: True, confirm=lambda lines: True,
                       activate=activation.activate, work=self.work, siem_targets=(), **self.freeze)

    def resume(self):
        recovery.resume(self.live, confirm=lambda lines: True, activate=activation.activate, **self.freeze)

    def abandon(self):
        recovery.abandon(self.live, **self.services)


@pytest.fixture
def move(kit, hub, connection, pg_db, pg_cluster, monkeypatch, tmp_path):  # noqa: F811
    """Events in the database, Enterprise switched off, events in the files."""
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:
        admin.execute("GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO sw_owner")
    refusals = preflight._data_refusals     # the verified backup is not this test's subject
    monkeypatch.setattr(preflight, "_data_refusals", lambda facts, now: (
        r for r in refusals(facts, now) if not r.code.startswith("backup")))
    # nor is the look that compares the database with a running service's answers; the trial activation before it runs
    monkeypatch.setattr(recovery.import_look, "check_frozen", lambda *args: None)
    secrets_store.encrypt_secret("made", "up")     # a Hub with Enterprise has its master key before the move
    config.save({**config.load(), "inventory_backend": "native"})    # only the built-in inventory is moved
    inventory_database.create_empty(hub.inventory / "inventory.db")
    kit.pair("on-1")
    _off(kit)
    kit.pair("off-1")
    kit.pair("off-2")
    _spool_waits()
    assert shut(kit)
    moving = Move(hub, tmp_path)
    moving.chained = {e["entry_hash"] for e in kit.filed() if e.get("entry_hash")}
    assert moving.chained
    return moving


def _spool_waits():
    """An event of the root's that nothing has drained yet."""
    audit_spool.spool_event(source="root", kind="device.paired", severity="info",
                            subject={"type": "hub", "id": "waiting"}, actor={"type": "hub"}, data={"kind": "phone"})


def _during(kit, monkeypatch, fail: bool) -> list:
    """Inside the activation's transaction, behind the waiting rows: no other writer gets in, to the trail or to a
    spool, and (`fail`) the transaction ends there. Answers one entry per call."""
    real = activation.intake_state_c.save
    calls: list = []    # one entry per activation that got this far

    def save(*args, **kwargs):
        calls.append(1)
        kit.conn.execute("SET lock_timeout = '1s'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            kit.database_writes(1)
        kit.conn.execute("RESET lock_timeout")
        with pytest.raises(dm.DatastoreRefused):
            _spool_waits()
        if fail and len(calls) == 1:
            raise RuntimeError("stopped")
        return real(*args, **kwargs)

    monkeypatch.setattr(activation.intake_state_c, "save", save)
    return calls


def _all_once(kit, move):
    assert dm.read_mode().mode == dm.ENTERPRISE_PG and not shut(kit)
    for source in ("service", "root"):
        audit_spool.drain(source=source)
    kit.pair("after")
    held = kit.marks()    # every mark in the database's trail
    assert {m: held.count(m) for m in MARKS if held.count(m) != 1} == {}
    hashes = kit.conn.execute("SELECT hash FROM audit.event WHERE hash IS NOT NULL")
    assert move.chained <= {bytes(h).hex() for (h,) in hashes}
    ok, breaks, broken_id = verified(kit)
    assert ok and not broken_id, breaks


def test_a_move_after_the_switch_off(kit, move, monkeypatch):
    calls = _during(kit, monkeypatch, fail=False)
    move.start()
    assert calls
    _all_once(kit, move)


def test_a_failed_move_leaves_the_trail_shut_and_resumes(kit, move, monkeypatch):
    _during(kit, monkeypatch, fail=True)
    with pytest.raises(RuntimeError, match="stopped"):
        move.start()
    assert dm.read_mode().mode == dm.MIGRATING and shut(kit)
    move.resume()
    _all_once(kit, move)


def test_an_abandoned_move_leaves_the_trail_shut_and_a_new_one_works(kit, move, monkeypatch):
    _during(kit, monkeypatch, fail=True)
    with pytest.raises(RuntimeError, match="stopped"):
        move.start()
    move.abandon()
    assert dm.read_mode().mode == dm.LEGACY_SPLIT and shut(kit)
    move.start()
    _all_once(kit, move)
