"""E.11, the switch on and what a cut leaves: the trail opens with the import, a switch off carries while the trail is
open, who reads security events while the handover is open, the spool's way to the files in batches.

Real code and a real PostgreSQL, held in place by the order of the calls; the stand-ins are test_w01_e11_handover's."""
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_w01_e11_handover import DROPIN, Cut, _fail, _off, _on, connection, hub, kit, no_late_note  # noqa: F401

from spoolwarden import audit_read, config, event_sink, events, status
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import audit_spool, cluster, event_import, migrate
from spoolwarden.enterprise.store.conversion_validate import _verdict
from spoolwarden.enterprise.store.errors import StoreUnavailable

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs fcntl: the transition lock is flock, which the Windows Hub does not use")    # every case moves the mode under the lock


def verified(kit):
    v = _verdict(kit.conn)    # the trail's own check
    return v.ok, list(v.breaks), v.broken_id


def outcome(kit, marks):
    """Switch on and let the waiting events in; every mark exactly once in the database and the trail verifies."""
    _on(kit)
    for source in ("service", "root"):
        audit_spool.drain(source=source)
    held = kit.marks()    # every mark in the database's trail
    assert {m: held.count(m) for m in marks if held.count(m) != 1} == {}
    assert kit.missing() == []
    ok, breaks, broken_id = verified(kit)
    assert ok and not broken_id, breaks


def refuse_owner(patch):
    """The owner's login fails while the database is up."""
    patch.setattr(cluster, "_owner_connect_kwargs",
                  lambda _cfg=None: {"conninfo": "host=/nonexistent dbname=x user=sw_owner connect_timeout=1"})


def status_drain() -> None:
    """Both spools, as a command beside the apply tries them; a shut trail refuses and the events keep waiting."""
    for source in ("service", "root"):
        try:
            audit_spool.drain(source=source)
        except StoreUnavailable:
            pass


def shut(kit) -> bool:
    """Whether the database refuses an event now."""
    try:
        kit.database_writes(1)
    except psycopg.errors.LockNotAvailable:
        return True
    return False


@pytest.mark.parametrize("trail", ["shut by the off", "left open by the off"])
@pytest.mark.parametrize("where", ["before the trial", "between sessions and import"])
def test_a_writer_in_the_switch_on_window(kit, where, trail, monkeypatch):
    """A root command (or the Hub of a remote database) writes, and `status` drains, while the switch on runs."""
    kit.database_writes(1)
    if trail == "shut by the off":
        _off(kit)
    else:    # as a first switch on: nothing has shut the trail yet
        kit.settings(False)
        with monkeypatch.context() as patch:
            refuse_owner(patch)
            kit.carry()
    kit.pair("off-1")
    kit.pair("off-2")
    kit.settings(True)
    after = where == "between sessions and import"    # write once the step has run, else before it
    owner, name = (cluster, "end_all_sessions") if after else (event_import, "check_switch_on")
    real = getattr(owner, name)    # the step the writer arrives beside

    def cut_in(*a, **k):
        result = real(*a, **k) if after else None
        kit.pair("in-window")
        status_drain()    # what `status` does beside the apply
        return result if after else real(*a, **k)

    monkeypatch.setattr(owner, name, cut_in)
    outcome(kit, ["off-1", "off-2", "in-window"])


@pytest.mark.parametrize("dbn,filen", [(1, 1), (1, 3), (3, 1)])
def test_switch_on_ended_between_import_and_dropins_then_off(kit, dbn, filen):
    """The on apply imported and then failed or was killed before the drop-ins; the owner switches off again."""
    kit.database_writes(1)
    _off(kit)
    kit.pair("off-1")
    (kit.root / DROPIN.lstrip("/")).unlink(missing_ok=True)
    kit.settings(True)
    cluster.migrate_and_import_events(db_cfg={}, end_sessions=True, run_self_check=False)
    marks = ["off-1"]
    for n in range(dbn):
        kit.pair(f"db-{n}")
        marks.append(f"db-{n}")
    kit.settings(False)
    kit.carry()
    for n in range(filen):
        kit.pair(f"file-{n}")
        marks.append(f"file-{n}")
    outcome(kit, marks)


def test_owner_login_refused_while_the_database_is_up(kit, monkeypatch):
    kit.database_writes(2)
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    real = audit_spool.drain_to_files    # the pass over the spool
    calls: list = []    # one entry per pass over the spool

    def drain():
        if not calls:
            kit.pair("after-carry")      # the drop-ins are still there: the database takes it, nothing is shut
        calls.append(1)
        return real()

    monkeypatch.setattr(audit_spool, "drain_to_files", drain)
    with monkeypatch.context() as p:
        refuse_owner(p)
        kit.carry()
    kit.pair("off-1")
    kit.pair("off-2")
    outcome(kit, ["on-1", "window", "after-carry", "off-1", "off-2"])


def test_owner_login_refused_and_again_off_and_on(kit, monkeypatch):
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    with monkeypatch.context() as p:
        refuse_owner(p)
        kit.carry()
    kit.pair("off-1")
    outcome(kit, ["on-1", "window", "off-1"])
    kit.pair("on-2")
    _off(kit)
    kit.pair("off-2")
    outcome(kit, ["on-1", "window", "off-1", "on-2", "off-2"])


@pytest.mark.parametrize("step", ["note_database_head", "_put_chain_head_raw", "carry"])
def test_an_ordinary_error_inside_the_carry(kit, step, monkeypatch):
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    real = getattr(events.EventStore, step)    # the step that fails once
    tries: list = []    # one entry per call

    def fails(self, *a, **k):
        tries.append(1)
        if len(tries) == 1:
            raise OSError(28, "No space left on device")
        return real(self, *a, **k)

    monkeypatch.setattr(events.EventStore, step, fails)
    kit.carry()
    kit.pair("off-1")
    kit.pair("off-2")
    outcome(kit, ["on-1", "window", "off-1", "off-2"])


def test_a_late_writer_stays_in_the_spool(kit):
    """It chose the database just before the drop-ins went and is refused after the second pass."""
    kit.pair("on-1")
    kit.settings(False)
    store = events.store()    # the database's store, chosen before the switch off
    assert isinstance(store, events.PgEventStore)
    kit.carry()
    kit.pair("off-1")
    event_sink.StoreSink(store).write("device.paired", {"type": "hub", "id": "late"}, {"type": "hub"}, {"kind": "phone"})
    kit.pair("off-2")
    kit.settings(True)
    kit.take()
    audit_spool.drain(source="service")
    audit_spool.drain(source="root")
    outcome(kit, ["on-1", "off-1", "off-2", "late"])


def test_kept_on_after_a_cut_switch_off(kit, monkeypatch):
    """The trail is shut, then the settings say on again and no apply runs: what waits is all there after an apply."""
    kit.pair("on-1")
    kit.settings(False)
    with monkeypatch.context() as patch:
        _fail(patch, cluster, "_close_event_trail", after=True)
        with pytest.raises(Cut):
            kit.carry()
    kit.settings(True)
    for n in range(3):
        kit.pair(f"kept-{n}")
    status_drain()
    kit.take()
    for source in ("service", "root"):
        audit_spool.drain(source=source)
    kit.pair("then")
    outcome(kit, ["on-1", "kept-0", "kept-1", "kept-2", "then"])


def test_spooled_last_month_and_owner_kind_and_condition(kit):
    old = (datetime.now(timezone.utc).replace(day=1) - timedelta(days=2)).replace(microsecond=0)    # last month
    hub_ = {"type": "hub", "id": "x"}    # actor and subject of the events spooled here
    kit.pair("on-1")
    kit.settings(False)
    audit_spool.spool_event(kind="device.paired", severity="info", subject={"type": "hub", "id": "old"}, actor=hub_,
                            data={"kind": "phone"}, at=old)
    audit_spool.spool_event(kind="audit.restored", severity="warn", subject=hub_, actor=hub_,
                            data={"result": "refused"}, source="root")
    audit_spool.spool_event(kind="enterprise.db_state", severity="bad", subject={"type": "hub", "id": "cond"},
                            actor=hub_, data={"state": "x"}, condition=("db:x", "raised"))
    audit_spool.spool_event(kind="no such kind!", severity="info", subject={"type": "hub", "id": "odd"}, actor=hub_,
                            data={})
    kit.carry()
    kit.pair("off-1")
    outcome(kit, ["on-1", "old", "off-1"])


def test_a_restore_holds_the_spool(kit):
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    with audit_spool.restore_guard() as ok:
        assert ok is not False
        with pytest.raises(Exception):
            kit.carry()
    kit.pair("between")
    kit.carry()
    kit.pair("off-1")
    outcome(kit, ["on-1", "window", "between", "off-1"])


@pytest.mark.parametrize("quiet_on", [True, False])
def test_many_writers_all_the_time(kit, quiet_on):
    """Six writers through the sink over four switches off and on: every one once, the trail whole."""
    stop = threading.Event()    # ends the writers
    hold = threading.Event()    # asks the writers to pause for a switch on
    lock = threading.Lock()    # guards `sent`
    sent: list = []    # the marks written
    idle: dict = {}    # writer number -> whether it is paused

    def writer(w):
        n = 0
        while not stop.is_set():
            if quiet_on and hold.is_set():
                idle[w] = True
                time.sleep(0.01)
                continue
            idle[w] = False
            mark = f"w{w}-{n}"
            n += 1
            event_sink.StoreSink().write("device.paired", {"type": "hub", "id": mark}, {"type": "hub"},
                                         {"kind": "phone"})
            with lock:
                sent.append(mark)

    writers = [threading.Thread(target=writer, args=(w,)) for w in range(6)]
    for thread in writers:
        thread.start()
    try:
        for _ in range(4):
            time.sleep(0.6)
            kit.settings(False)
            time.sleep(0.2)
            kit.carry()
            time.sleep(0.5)
            if quiet_on:
                hold.set()
                while not all(idle.get(w) for w in range(6)):
                    time.sleep(0.01)
            kit.settings(True)
            time.sleep(0.05)
            kit.take()
            hold.clear()
    finally:
        stop.set()
        for thread in writers:
            thread.join()
    outcome(kit, sent)


@pytest.mark.parametrize("role", ["sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_backup",
                                  "sw_inventory_r", "sw_inventory_w"])    # bootstrap.sql's logins but the owner
def test_who_may_open_or_close_the_trail(kit, pg_db, pg_cluster, role):
    kit.settings(False)
    kit.carry()
    conn = psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user=role), autocommit=True)    # a failed login fails
    allowed = []    # the statements the role got through
    with conn:
        conn.execute("SET default_transaction_read_only = off")    # any role may; the refusal must not rest on it
        for query in ("DROP FUNCTION audit.event_closed() CASCADE",
                      "DROP TRIGGER event_closed ON audit.event",
                      "ALTER TABLE audit.event DISABLE TRIGGER event_closed",
                      "CREATE TRIGGER zz BEFORE INSERT ON audit.event FOR EACH ROW EXECUTE FUNCTION audit.event_closed()",
                      "SET session_replication_role = replica",
                      "CREATE FUNCTION audit.zz() RETURNS int LANGUAGE sql AS 'SELECT 1'"):
            try:
                conn.execute(query)
                allowed.append(query)
            except psycopg.Error:
                pass
    assert allowed == []


def test_what_a_hub_started_with_enterprise_off_shows_in_the_window(kit):
    """A Hub (re)started while the settings say off, before the handover: its routes decide with module_on=False."""
    def failed_logins() -> list:
        got = events.store().read(0, 1000, audit=audit_read.decide(None, module_on=False))["events"]
        return [e for e in got if e["kind"] == "auth.login_failed"]

    event_sink.StoreSink().write("auth.login_failed", {"type": "hub"}, {"type": "hub"},
                                 {"username": "secret-name", "ip": "192.0.2.9", "method": "password"})
    kit.settings(False)
    assert failed_logins() == []


def test_the_lock_is_not_to_be_had(kit, pg_db, pg_cluster, monkeypatch):
    """A writer holds the head for longer than the wait: the apply stops, nothing is shut, the next one goes through."""
    kit.pair("on-1")
    kit.settings(False)
    real = cluster._close_event_trail    # the shut, run below with a one-second lock wait

    def quick(conn):
        execute = psycopg.Cursor.execute

        def shorter(self, query, *a, **k):
            return execute(self, query.replace("60s", "1s") if isinstance(query, str) else query, *a, **k)

        with monkeypatch.context() as patch:
            patch.setattr(psycopg.Cursor, "execute", shorter)
            return real(conn)

    monkeypatch.setattr(cluster, "_close_event_trail", quick)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_service_w")) as held:
        held.execute("SELECT api.event_append(now(), 'device.paired', 'info', ARRAY['hub','held','M'], "
                     "ARRAY['hub','',''], NULL, NULL, ARRAY['kind'], ARRAY['phone'], NULL)")
        with pytest.raises(Exception):
            kit.carry()
        held.commit()
    kit.pair("between")
    kit.carry()
    kit.pair("off-1")
    outcome(kit, ["on-1", "held", "between", "off-1"])


@pytest.mark.parametrize("nth", [1, 2])
def test_an_ordinary_error_in_the_spool_pass_then_again(kit, nth, monkeypatch):
    """The disk is full while a waiting event is written to the files; the apply stops and is run again."""
    kit.settings(False)
    for m in ("a", "b", "c"):
        audit_spool.spool_event(kind="device.paired", severity="info", subject={"type": "hub", "id": m},
                                actor={"type": "hub"}, data={"kind": "phone"})
    real = events.EventStore._commit    # the files' own write
    writes: list = []    # one entry per write tried

    def full(self, ev):
        writes.append(1)
        if len(writes) == nth:
            raise OSError(28, "No space left on device")
        return real(self, ev)

    with monkeypatch.context() as patch:
        patch.setattr(events.EventStore, "_commit", full)
        with pytest.raises(Exception):
            kit.carry()
    kit.pair("between")
    kit.carry()
    kit.pair("off-1")
    outcome(kit, ["a", "b", "c", "between", "off-1"])


def test_cut_after_the_shut_then_the_database_does_not_answer(kit, monkeypatch):
    """Shut and carried half, then a reset; at the next apply the owner's login fails: +10000 over a shut trail."""
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    with monkeypatch.context() as patch:
        _fail(patch, cluster, "_close_event_trail", after=True)
        with pytest.raises(Cut):
            kit.carry()
    kit.pair("shut")
    with monkeypatch.context() as patch:
        refuse_owner(patch)
        kit.carry()
    kit.pair("off-1")
    outcome(kit, ["on-1", "window", "shut", "off-1"])
    kit.pair("on-2")
    _off(kit)
    kit.pair("off-2")
    outcome(kit, ["on-1", "window", "shut", "off-1", "on-2", "off-2"])


def test_carried_spool_taken_then_on_without_finishing_the_off(kit, monkeypatch):
    """Killed with the spool in the files and the drop-ins there; the owner switches on again at once."""
    kit.pair("on-1")
    kit.settings(False)
    kit.pair("window")
    real = cluster.carry_events_to_files    # the carry, with one more event spooled right after it

    def carry(**k):
        result = real(**k)
        kit.pair("spooled")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(cluster, "carry_events_to_files", carry)
        _fail(patch, executor, "_write_enterprise_db_dropins")
        with pytest.raises(Cut):
            kit.carry()
    kit.pair("waits")
    kit.settings(True)
    kit.pair("still-shut")
    kit.take()
    for source in ("service", "root"):
        audit_spool.drain(source=source)
    kit.pair("on-2")
    outcome(kit, ["on-1", "window", "spooled", "waits", "still-shut", "on-2"])


ON_CUTS = {    # name of the step of a switch on -> (whose function ends the apply, its name, how, shut afterwards)
    "migrations": (migrate, "run_migrations", {"after": True}, True),
    "writers shut out": (cluster, "_close_event_trail", {"after": True}, True),
    "trial import": (event_import, "check_switch_on", {"after": True}, True),
    "sessions ended": (cluster, "end_all_sessions", {"after": True}, True),
    "trail opened, import not in": (event_import, "open_trail", {"nth": 2, "after": True}, True),
    "import begun, not committed": (event_import, "_backup_role_name", {"nth": 2, "after": True}, True),
    "import in": (event_import, "import_from_files", {"nth": 2, "after": True}, False),
    "no drop-ins yet": (event_import.trail_word, "clear", {}, False),
}


@pytest.mark.parametrize("then", ["on", "off"])
@pytest.mark.parametrize("step", list(ON_CUTS))
def test_a_switch_on_cut_at_each_step_runs_again(kit, step, then, monkeypatch):
    owner, name, how, closed = ON_CUTS[step]    # where the apply ends, and whether the trail is shut then
    kit.database_writes(1)
    _off(kit)
    kit.pair("off-1")
    kit.settings(True)
    with monkeypatch.context() as patch:
        _fail(patch, owner, name, **how)
        with pytest.raises(Cut):
            kit.take()
    kit.conn.rollback()
    assert shut(kit) == closed    # until the import is in, no writer gets a number
    kit.pair("after-the-cut")
    marks = ["off-1", "after-the-cut"]    # every one must be in the trail once
    if then == "off":
        kit.settings(False)
        kit.carry()
        kit.pair("off-2")
        marks.append("off-2")
    outcome(kit, marks)


def test_a_switch_on_that_stops_leaves_the_trail_shut(kit, monkeypatch):
    def stop(*_args, **_kwargs):
        raise event_import.SwitchOnStopped("no")

    kit.database_writes(1)
    _off(kit)
    kit.pair("off-1")
    before = kit.filed()    # the files' events, which must stay as they are
    kit.settings(True)
    with monkeypatch.context() as patch:
        patch.setattr(event_import, "check_switch_on", stop)
        with pytest.raises(event_import.SwitchOnStopped):
            kit.take()
    assert shut(kit)
    kit.pair("waits")
    assert kit.filed() == before and audit_spool.backlog_count(source="all") == 1
    kit.settings(False)
    kit.carry()
    outcome(kit, ["off-1", "waits"])


def test_a_later_off_apply_leaves_the_files_head_alone(kit, monkeypatch):
    """The off could not shut the database, the files went on: the database's older head is not carried over them."""
    kit.database_writes(1)
    kit.settings(False)
    with monkeypatch.context() as patch:
        refuse_owner(patch)
        kit.carry()
    kit.pair("off-1")
    head = events.EventStore(kit.folder).chain_head()    # the last file event's
    kit.carry()
    assert events.EventStore(kit.folder).chain_head() == head
    outcome(kit, ["off-1"])


def test_every_reader_keeps_the_audit_right_until_the_handover(kit):
    def may() -> bool:
        return audit_read.decide(None, module_on=False).allowed    # nobody signed in, the page not unlocked

    kit.settings(False)
    assert not may() and audit_read.still_on(False)
    assert audit_read.decide(None, unlocked=True, module_on=False).allowed    # the unlocked Hub page still reads
    kit.carry()
    assert may() and not audit_read.still_on(False)


def test_the_spool_lock_is_given_back_between_batches(kit, monkeypatch):
    waiting = 60    # files spooled, more than two batches
    hub_ = {"type": "hub", "id": "x"}    # their actor
    kit.settings(False)
    for i in range(waiting):
        audit_spool.spool_event(kind="device.paired", severity="info", subject={"type": "hub", "id": f"s{i}"},
                                actor=hub_, data={"kind": "phone"})
    real = audit_spool._drain_lock    # the spool directory's lock
    left = []    # the files waiting each time the service spool's lock is asked for

    def lock(directory):
        if directory == audit_spool.spool_dir("service"):
            left.append(audit_spool.backlog_count(source="service"))
            if len(left) == 2:    # a writer adds in between
                audit_spool.spool_event(kind="device.paired", severity="info",
                                        subject={"type": "hub", "id": "between"}, actor=hub_, data={"kind": "phone"})
        return real(directory)

    monkeypatch.setattr(audit_spool, "_drain_lock", lock)
    kit.carry()
    assert left[:2] == [waiting, waiting - audit_spool._FILES_BATCH]
    taken = [e["subject"]["id"] for e in kit.filed() if e["kind"] == "device.paired" and e["id"] > 3]    # in file order
    assert taken == [f"s{i}" for i in range(waiting)] + ["between"]
    assert audit_spool.backlog_count(source="all") == 0


@pytest.mark.parametrize("step", ["_write_enterprise_db_dropins", "_write_enterprise_key_dropins"])
def test_status_says_an_off_apply_was_not_finished_after_the_dropins(kit, step, monkeypatch):
    real = executor.switch_off_unfinished    # asked below under the test's root
    monkeypatch.setattr(executor, "switch_off_unfinished", lambda at=kit.root: real(at))

    def said() -> list:
        return [r for r in status.rows(config.load(), None, live_key=False) if r.key == "events.handover"]

    kit.settings(False)
    with monkeypatch.context() as patch:
        _fail(patch, executor, step, after=step == "_write_enterprise_db_dropins")
        with pytest.raises(Cut):
            kit.carry()
    (row,) = said()
    assert "not finished" in row.text and "modules apply" in row.fix
    kit.carry()
    assert said() == []
