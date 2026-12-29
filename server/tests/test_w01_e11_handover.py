"""E.11: between "settings say off" and the carry the numbering and the chain are still the database's, so the events
are too; the store changes when the apply has handed both to the files.

Real code: the watcher's round, StoreSink, the apply's Enterprise step in both directions of the carry, the audit
spool, the file store, a real PostgreSQL. Held in place by the order of the calls. Stands in for the Hub: the database
question has no answer for a Hub without the group (one patch), the owner's connection goes to the test cluster and
the database drop-in lives under a folder of the test (one patch each)."""
import os
import threading
import time

import pytest
from test_w01_t06_3 import hub  # noqa: F401 - fixture
from test_w01_t06_8_chain import connection, no_late_note  # noqa: F401 - fixtures

from spoolwarden import apply, audit_read, config, database_ask, datastore_mode as dm, event_sink, events, modules
from spoolwarden import status, watch
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import audit_spool, cluster, event_import, pool
from spoolwarden.enterprise.store.errors import StoreUnavailable

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs fcntl: the transition lock is flock, which the Windows Hub does not use")    # every case moves the mode under the lock

DROPIN = executor.ENTERPRISE_DB_DROPIN.format(unit=executor.ENTERPRISE_DB_UNITS[0])    # what the "on" apply leaves behind


class Cut(BaseException):
    """The apply ends here, as a killed process does: nothing on the way takes it for a failure it can go around."""


class Hub:
    """One installation in the order of its steps."""

    def __init__(self, conn, monkeypatch, root):
        self.conn = conn                                    # reads what the database holds
        self.folder = config.paths().state / "events"       # the file store
        self.patch = monkeypatch
        self.root = root                                    # the apply's "/"

    def settings(self, on: bool) -> None:
        """The first thing a switch does: the page and the command both save before the apply runs."""
        cfg = config.load()
        names = set(modules.enabled(cfg)) - {"enterprise"} | ({"enterprise"} if on else set())
        config.save({**cfg, "modules": modules.module_map(names, cfg)})
        assert ("enterprise" in modules.enabled(config.load_bootstrap())) == on

    def record(self, mode: str) -> None:
        """The apply's datastore_recompute, with the copy the apply reads under its root."""
        with dm.record_lock():
            dm.write_record(dm.transition(dm.read_mode().record, mode))
        dm.forget_cache()
        copy = self.root / dm.record_path().as_posix().lstrip("/")
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(dm.record_path().read_bytes())

    def carry(self) -> None:
        """The apply's Enterprise step with the module off."""
        ex = apply._Exec(lambda cmd: None, self.root, self.root)
        ex.dry = False
        executor._enterprise_db(ex, "off")

    def take(self) -> int:
        """The apply's Enterprise step with the module on: the import, then the drop-in."""
        taken = cluster.migrate_and_import_events(db_cfg={}, end_sessions=True, run_self_check=False)[1]
        dropin = self.root / DROPIN.lstrip("/")
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text("[Service]\n", encoding="utf-8")
        return taken

    def look(self, answer: bool) -> None:
        """The first round of a Hub just started: a new Loop, as a new process has."""
        def question():
            raise StoreUnavailable("no", reason="connect_failed")
        with self.patch.context() as patch:
            patch.setattr(database_ask, "_HEARD", [])
            patch.setattr(database_ask, "_LAST", [])
            patch.setattr(pool, "_POOLED_ASK", {})
            if not answer:
                patch.setattr(database_ask, "_question", question)
            watch.Loop(event_sink.StoreSink(), devices=lambda: []).tick()

    def database_writes(self, n: int) -> None:
        for _ in range(n):
            self.conn.execute(
                "SELECT api.event_append(now(), 'device.paired', 'info', ARRAY['hub','x','X'], ARRAY['hub','',''],"
                " NULL, NULL, ARRAY['kind'], ARRAY['phone'], NULL)")

    def file_writes(self, n: int) -> None:
        """A security event of a Hub process: into whatever store the sign says."""
        for _ in range(n):
            event_sink.StoreSink().write("device.paired", {"type": "hub", "id": "x"}, {"type": "hub"}, {"kind": "phone"})

    def pair(self, mark: str) -> None:
        """One security event that can be told from every other."""
        event_sink.StoreSink().write("device.paired", {"type": "hub", "id": mark}, {"type": "hub"}, {"kind": "phone"})

    def filed(self) -> list[dict]:
        return event_import._read_all_file_events(events.EventStore(self.folder))

    def missing(self) -> list[int]:
        """Chained file events the database does not hold, by hash."""
        held = {bytes(h).hex() for (h,) in self.conn.execute("SELECT hash FROM audit.event WHERE hash IS NOT NULL")}
        return [e["id"] for e in self.filed() if e.get("entry_hash") and e["entry_hash"] not in held]

    def marks(self) -> list[str]:
        """The subjects of the pairings the database holds."""
        return [s for (s,) in self.conn.execute(
            "SELECT subject_id FROM audit.event WHERE kind = 'device.paired' ORDER BY id")]

    def kinds(self, kind: str) -> int:
        return self.conn.execute("SELECT count(*) FROM audit.event WHERE kind = %s", (kind,)).fetchone()[0]

    def read(self, since: int) -> list[dict]:
        """What a forwarding reader or a phone is given after its cursor."""
        return events.store().read(since, 1000, audit=audit_read.token("store-bookkeeping"))["events"]


@pytest.fixture
def kit(hub, connection, pg_db, pg_cluster, monkeypatch, tmp_path, provision_audit_parent):  # noqa: F811
    """Enterprise was on and off before, with three file events; it is now being switched on again from the page."""
    monkeypatch.setattr(cluster, "_owner_connect_kwargs",
                        lambda _cfg=None: {"conninfo": pg_cluster.conninfo(dbname=pg_db, user="sw_owner")})
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: None)
    root = tmp_path / "root"
    was_on = executor.enterprise_was_on
    monkeypatch.setattr(executor, "enterprise_was_on", lambda at=root: was_on(at))
    provision_audit_parent()
    found = Hub(connection, monkeypatch, root)
    found.record(dm.HOME)
    found.settings(False)
    found.file_writes(3)
    found.settings(True)
    assert found.take() == 3
    found.record(dm.LEGACY_SPLIT)
    yield found
    pool_reset = __import__("spoolwarden.enterprise.store", fromlist=["reset_for_tests"]).reset_for_tests
    pool_reset()


def _away_during_the_switch_on(kit) -> None:
    """The look of the Hub that has not got the database's group yet: a mark, and no event in the files."""
    before = kit.filed()
    kit.look(answer=False)
    assert watch._outage_mark().exists() and kit.filed() == before


def _off(kit, between=lambda: None, after=lambda: None) -> None:
    kit.settings(False)
    between()                   # settings say off, the numbering is still the database's
    kit.carry()
    after()                     # the record stays LEGACY_SPLIT: database.xml is kept (datastore_mode.decide_root)


def _on(kit) -> int:
    kit.settings(True)
    return kit.take()


@pytest.mark.parametrize("stored", [1, 2])
def test_the_look_between_the_settings_and_the_carry(kit, stored):
    _away_during_the_switch_on(kit)
    kit.database_writes(stored)
    _off(kit, between=lambda: kit.look(answer=True))
    assert kit.kinds("enterprise.db_state") == 2 and len(kit.filed()) == 3
    kit.file_writes(2)
    assert _on(kit) == 2 and kit.missing() == []


def test_any_other_security_event_in_the_same_place(kit):
    kit.database_writes(1)
    _off(kit, between=lambda: kit.pair("window"))
    kit.file_writes(2)
    assert _on(kit) == 2 and kit.missing() == []
    assert kit.marks().count("window") == 1


def test_five_ahead_holds_all_events(kit):
    _away_during_the_switch_on(kit)
    kit.database_writes(5)
    _off(kit, between=lambda: kit.look(answer=True))
    kit.file_writes(2)
    assert _on(kit) == 2 and kit.missing() == []
    assert kit.kinds("enterprise.db_state") == 2 and len(kit.marks()) == 3 + 5 + 2


@pytest.mark.parametrize("stored", [1, 2, 5])
def test_control_the_same_look_after_the_carry(kit, stored):
    _away_during_the_switch_on(kit)
    kit.database_writes(stored)
    _off(kit, after=lambda: kit.look(answer=True))
    kit.file_writes(2)
    assert _on(kit) == 4 and kit.missing() == []


def test_control_no_look_in_the_switch_off(kit):
    _away_during_the_switch_on(kit)
    kit.database_writes(2)
    _off(kit)
    kit.file_writes(2)
    assert _on(kit) == 2 and kit.missing() == []


def test_control_a_look_without_a_mark(kit):
    kit.database_writes(2)
    _off(kit, between=lambda: kit.look(answer=True))
    kit.file_writes(2)
    assert _on(kit) == 2 and kit.missing() == []


def test_the_look_in_the_switch_on_writes_no_file_event(kit):
    """Settings say on, the record still HOME, a mark open: the round closes it, but not into the files."""
    _away_during_the_switch_on(kit)
    _off(kit)
    kit.record(dm.HOME)
    kit.settings(True)
    before = kit.filed()
    kit.look(answer=True)
    assert kit.filed() == before and watch._outage_mark().exists()
    assert kit.take() == 0 and kit.missing() == []


def _fail(patch, owner, name: str, *, nth: int = 1, after: bool = False) -> None:
    """The `nth` call of `owner.name` ends the apply, before or after doing its work."""
    real = getattr(owner, name)
    calls = []    # one entry per call so far

    def cut(*args, **kwargs):
        calls.append(1)
        if len(calls) != nth:
            return real(*args, **kwargs)
        if after:
            real(*args, **kwargs)
        raise Cut(name)

    patch.setattr(owner, name, cut)


CUTS = {    # name of the step -> (whose function ends the apply, its name, how)
    "shutting the writers out": (cluster, "_close_event_trail", {}),
    "writers shut out": (cluster, "_close_event_trail", {"after": True}),
    "high water carried": (events.EventStore, "note_database_head", {}),
    "chain head": (events.EventStore, "_put_chain_head_raw", {}),
    "before the spool": (audit_spool, "drain_to_files", {}),
    "a spooled event not written": (events.EventStore, "_commit", {}),
    "written, its file not retired": (audit_spool, "_unlink_file", {}),
    "written and retired": (audit_spool, "_unlink_file", {"after": True}),
    "spool taken, drop-ins there": (executor, "_write_enterprise_db_dropins", {}),
    "drop-ins gone": (executor, "_write_enterprise_db_dropins", {"after": True}),
    "after the second pass": (audit_spool, "drain_to_files", {"nth": 2, "after": True}),
}


@pytest.mark.parametrize("step", list(CUTS))
def test_an_apply_cut_at_each_step_runs_again(kit, step, monkeypatch):
    owner, name, how = CUTS[step]
    real = event_import.carry_to_files
    written = []    # the marks of the events made during the switch off

    def pair(mark):
        kit.pair(mark)
        written.append(mark)

    def carried(**kwargs):
        pair(f"during-{len(written)}")    # the writers are shut out: this one waits in the spool
        return real(**kwargs)

    kit.database_writes(1)
    kit.settings(False)
    pair("window")
    with monkeypatch.context() as patch:
        patch.setattr(event_import, "carry_to_files", carried)
        _fail(patch, owner, name, **how)
        with pytest.raises(Cut):
            kit.carry()
    pair("after-the-cut")
    kit.carry()
    kit.carry()
    pair("done")
    assert audit_spool.backlog_count(source="all") == 0
    _on(kit)
    assert kit.missing() == []
    held = kit.marks()
    assert sorted(m for m in held if m != "x") == sorted(written)
    assert kit.kinds("audit.spool_broken") == 0


def test_the_spool_reaches_the_files_once_in_order_and_chained(kit, monkeypatch):
    real = event_import.carry_to_files

    def carried(**kwargs):
        for mark in ("first", "second", "second"):    # two equal events are two events
            kit.pair(mark)
        assert audit_spool.backlog_count(source="service") == 3
        return real(**kwargs)

    kit.database_writes(2)
    monkeypatch.setattr(event_import, "carry_to_files", carried)
    _off(kit)
    kit.pair("third")
    taken = [e for e in kit.filed() if e["id"] > 3]
    assert [e["subject"]["id"] for e in taken] == ["first", "second", "second", "third"]
    assert taken[0]["id"] > 5 and [b["prev_hash"] for b in taken[1:]] == [a["entry_hash"] for a in taken[:-1]]
    assert _on(kit) == 4 and kit.missing() == []


def test_a_break_in_the_spool_is_recorded_and_nothing_is_lost(kit, monkeypatch):
    real = event_import.carry_to_files

    def carried(**kwargs):
        kit.pair("kept")
        kit.pair("edited")
        for path in audit_spool.spool_dir("service").glob("*.xml"):
            if not path.name.startswith("."):
                path.write_bytes(path.read_bytes().replace(b'subject-id="edited"', b'subject-id="altered"'))
        return real(**kwargs)

    monkeypatch.setattr(event_import, "carry_to_files", carried)
    _off(kit)
    assert [e["subject"]["id"] for e in kit.filed() if e["kind"] == "device.paired"][3:] == ["kept", "altered"]
    assert [e["data"]["reason"] for e in kit.filed() if e["kind"] == "audit.spool_broken"] == ["hash_mismatch"]


def test_a_writer_in_the_middle_commits_first_and_is_in_the_head(kit, pg_db, pg_cluster):
    import psycopg

    kit.settings(False)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_service_w")) as writer:    # a real writer's login
        writer.execute("SELECT api.event_append(now(), 'device.paired', 'info', ARRAY['hub','middle','M'],"
                       " ARRAY['hub','',''], NULL, NULL, ARRAY['kind'], ARRAY['phone'], NULL)")

        def commit_when_the_carry_waits():
            for _ in range(600):
                if kit.conn.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone():
                    break
                time.sleep(0.05)
            writer.commit()

        other = threading.Thread(target=commit_when_the_carry_waits)
        other.start()
        kit.carry()
        other.join()
    kit.pair("next")
    held = kit.conn.execute("SELECT encode(chain_hash, 'hex') FROM audit.chain_head").fetchone()[0]
    assert [e["prev_hash"] for e in kit.filed() if e["subject"]["id"] == "next"] == [held]
    assert kit.marks()[-1] == "middle"
    with pytest.raises(psycopg.errors.LockNotAvailable):    # shut until the next switch on
        kit.database_writes(1)
    _on(kit)
    kit.database_writes(1)


def test_a_reader_sees_no_number_twice_over_two_switches(kit):
    seen: list[dict] = []    # everything the reader was given, in the order it came

    def look():
        seen.extend(kit.read(seen[-1]["id"] if seen else 0))

    kit.database_writes(2)
    look()
    for turn in ("one", "two"):
        kit.settings(False)
        kit.pair(f"{turn}-window")
        look()
        kit.carry()
        look()
        kit.pair(f"{turn}-off")
        look()
        _on(kit)
        kit.pair(f"{turn}-on")
        look()
    ids = [e["id"] for e in seen]
    assert ids == sorted(set(ids))
    assert [e["subject"]["id"] for e in seen if e["subject"]["id"].startswith(("one", "two"))] == [
        f"{turn}-{at}" for turn in ("one", "two") for at in ("window", "off", "on")]
    assert kit.missing() == []


def test_an_apply_that_never_runs_keeps_the_events_and_status_says_so(kit):
    def said():
        return [r for r in status.rows(config.load(), None, live_key=False) if r.key == "events.handover"]

    assert said() == []
    kit.settings(False)
    kit.pair("waiting")
    assert [e["subject"]["id"] for e in kit.read(3)] == ["waiting"]
    (row,) = said()
    assert "still go to the database" in row.text and "modules apply" in row.fix
    kit.carry()
    assert said() == []
