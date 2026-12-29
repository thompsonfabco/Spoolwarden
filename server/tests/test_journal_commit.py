import os
from datetime import datetime, timezone
from uuid import uuid4
from xml.etree import ElementTree as ET

import pytest
import test_datastore_conn
from test_datastore_conn import authority, bound  # noqa: F401
from spoolwarden import config, datastore_mode as dm, enterprise, event_sink, events, webhooks
from spoolwarden.enterprise import siem
from spoolwarden.enterprise.store import audit_spool, event_import
from spoolwarden.enterprise.store.repos import events as repo
from spoolwarden.events import sink as journal


def _windows_fixture_bytes(path):
    # Compare descriptor and path generations within each API. Windows can
    # report different change times for the same file through stat and fstat.
    def generation(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    before = path.lstat()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        assert os.path.samestat(before, opened)
        data = stream.read(dm.MAX_RECORD_BYTES + 1)
        assert len(data) == opened.st_size == before.st_size <= dm.MAX_RECORD_BYTES
        assert generation(opened) == generation(os.fstat(stream.fileno()))
        assert generation(before) == generation(path.lstat())
    return data


def _publish_fixture_record(record):
    """Supply the Linux guard's input on Windows, where the Hub has no record writer."""
    if os.name != "nt":
        with dm.record_lock():
            dm.write_record(record)
        return
    import msvcrt

    path = dm.record_path()
    with dm.record_lock_path().open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            stage = path.with_suffix(".tmp")
            with stage.open("xb") as stream:
                stream.write(dm.render(record))
                stream.flush()
                os.fsync(stream.fileno())
            stage.replace(path)
        finally:
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def snapshot(connect):
    with connect("postgres") as db:
        rows = db.execute("SELECT id, kind, written_by, actor_type, actor_id, value_names, value_values, "
                          "encode(hash,'hex'), encode(prev_hash,'hex') FROM audit.event ORDER BY id").fetchall()
        head = db.execute("SELECT last_id,chain_id,encode(chain_hash,'hex') FROM audit.chain_head WHERE singleton").fetchone()
        return rows, head


@pytest.mark.parametrize("case", [
    pytest.param("commit", marks=pytest.mark.datastore_legacy_split),
    pytest.param("abort", marks=pytest.mark.datastore_legacy_split),
    pytest.param("unavailable", marks=pytest.mark.datastore_record),
    pytest.param("refuse", marks=pytest.mark.datastore_record),
])
def test_sink_boundary(case, request, monkeypatch, tmp_path):
    if case in ("commit", "abort"):
        assert dm.read_mode().mode == dm.LEGACY_SPLIT
        config.save({"modules": {"enterprise": True}})
    else:
        if os.name == "nt":
            assert dm.read_mode().mode == dm.HOME
            # Exercise the record-based guard on a real database without changing
            # the platform used for journal files, locking or PostgreSQL.
            monkeypatch.setattr(dm, "windows", lambda: False)
            monkeypatch.setattr(dm, "_record_bytes", _windows_fixture_bytes)
            monkeypatch.setattr(test_datastore_conn, "_write", _publish_fixture_record)
        record = request.getfixturevalue("bound")
        assert dm.read_mode().record == record
    request.getfixturevalue("pg_store")
    connect = request.getfixturevalue("pg_role_conn")
    monkeypatch.setattr(journal, "_USE_PG_LAST", [])
    monkeypatch.setattr(enterprise, "is_enabled", lambda: True)
    monkeypatch.setattr(enterprise.policy, "get_toggles", lambda: {"siem_forwarding": True})
    target = event_sink.StoreSink()
    assert isinstance(target.store, events.PgEventStore)
    monkeypatch.setattr(event_sink, "_sink", target)
    sent, hooks, appends, notes, spooled, refused = [], [], [], [], [], []
    monkeypatch.setattr(siem, "enqueue", sent.append)
    monkeypatch.setattr(webhooks, "enqueue", hooks.append)
    monkeypatch.setattr(webhooks, "_path", lambda: tmp_path / "noqueue")
    original_spool = audit_spool.spool_event
    def spool(**kwargs):
        spooled.append(kwargs["source"])
        return original_spool(**kwargs)
    monkeypatch.setattr(audit_spool, "spool_event", spool)
    def spool_state():
        return [(source, str(p.name), p.read_bytes()) for source in ("service", "root")
                for p in audit_spool.spool_dir(source).glob("*") if p.is_file()]
    assert not spool_state()
    repo.reset_high_note_throttle()
    note = events.EventStore().root / repo.DB_HIGH_NOTE
    assert not note.exists()
    before = snapshot(connect)
    assert not before[0] and before[1][0] == 0
    write_note = repo.write_db_high_note
    def observe_note(*args, **kwargs):
        visible = snapshot(connect)[1][0]
        result = write_note(*args, **kwargs)
        notes.append((visible, result))
        return result
    monkeypatch.setattr(repo, "write_db_high_note", observe_note)
    original = repo.append_via_api
    def append(*args, **kwargs):
        provisional = original(*args, **kwargs)
        appends.append(provisional)
        if case == "abort":
            raise OSError("controlled abort after provisional append")
        return provisional
    monkeypatch.setattr(repo, "append_via_api", append)
    if case == "unavailable":
        check = events.EventStore._check_mode
        def observe_guard(self, code):
            try:
                return check(self, code)
            except dm.DatastoreRefused as exc:
                refused.append((code, exc.reason))
                raise
        monkeypatch.setattr(events.EventStore, "_check_mode", observe_guard)
    if case == "refuse":
        _publish_fixture_record(dm.transition(record, dm.RECOVERY_REQUIRED, reason="cutover_row"))
        assert dm.read_mode().mode == dm.RECOVERY_REQUIRED
    def emit():
        return event_sink.emit("auth.login", "hub", {"method": "local"}, actor={"type":"user","id":"probe"})
    event = None
    with event_sink.capture() as captured:
        if case == "refuse":
            with pytest.raises(dm.DatastoreRefused) as caught:
                emit()
            assert caught.value.reason == "cutover_row"
            refused.append((caught.value.mode, caught.value.reason))
        else:
            event = emit()
    rows, head = snapshot(connect)
    if case == 'unavailable':
        with pytest.raises(dm.DatastoreRefused) as blocked:
            events.EventStore().read_note(repo.DB_HIGH_NOTE)
        assert blocked.value.reason == 'sealed_source'
        print('Independent post-commit O04b read refused. Normal throttle retained.')
    local = ET.parse(note).getroot().attrib if note.exists() else None
    files = spool_state()
    print(case, "provisional", appends, "rows", rows, "head", head, "initial", before[1],
          "note attempts (visible ID, wrote)", notes, "local", local, "refusals", refused,
          "capture", len(captured), "SIEM", len(sent), "hook", len(hooks),
          "spool calls", spooled, "spool files", len(files))
    assert not files and not spooled and not (tmp_path / "noqueue").exists()
    if case in ("abort", "refuse"):
        assert (rows, head) == before and event is None and sent == captured == hooks == []
        assert appends == ([1] if case == "abort" else [])
        assert not notes
        assert local is None, "uncommitted high-water marker ahead of the durable journal"
    else:
        assert event and captured == sent == hooks == [event]
        assert appends == [event["id"]] == [1]
        assert rows == [(1, "auth.login", "sw_service_w", "user", "probe", ["method"], ["local"],
                         event["entry_hash"], event["prev_hash"])]
        assert head == (1, 1, event["entry_hash"])
        if case == "commit":
            assert notes == [(1, True)]
            assert local and local["id"] == local["chain-id"] == "1"
            assert local["hash"] == head[2]
        else:
            assert local is None and notes == [(1, False)] and ("O04b", "sealed_source") in refused



@pytest.fixture
def publications(monkeypatch, pg_role_conn):
    repo.reset_high_note_throttle()
    seen = []
    original = repo.write_db_high_note

    def observe(last_id, **kw):
        seen.append((last_id, snapshot(pg_role_conn)[1][0]))
        return original(last_id, **kw)

    monkeypatch.setattr(repo, "write_db_high_note", observe)
    yield seen
    repo.reset_high_note_throttle()


def append(tx, sid=None):
    return repo.append_via_api(tx, at=datetime.now(timezone.utc), kind="hub.started", severity="info",
                               subject=("hub", "", ""), actor=("hub", "", ""), spool_id=sid)


def note_id():
    return event_import._read_db_high_note(events.EventStore())[0]


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("process", ["service", "helper"])
def test_direct_and_queued_coalesce(pg_store, pg_role_conn, publications, process):
    handle = pg_store[process].write
    with (handle.helper() if process == "helper" else handle.task("maintenance")) as tx:
        assert append(tx) == 1
        tx.event("auth.login", {"type": "hub"}, {"type": "hub"}, {"method": "local"})
        tx.event("hub.started", {"type": "hub"}, {"type": "hub"})
        assert not publications and not note_id()
    rows, head = snapshot(pg_role_conn)
    assert [row[2] for row in rows] == ["sw_" + process + "_w"] * 3
    assert head[:2] == (3, 2) and head[2] == rows[1][7]
    persisted = event_import._read_db_high_note(events.EventStore())
    print(process, "mixed committed", head, "persisted", persisted)
    assert publications == [(3, 3)] and persisted == head


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("prior", [False, True])
def test_abort_does_not_consume_throttle(pg_store, pg_role_conn, publications, prior):
    handle = pg_store["service"].write
    if prior:
        with handle.task("maintenance") as tx:
            assert append(tx) == 1
        repo.reset_high_note_throttle()
        publications.clear()
    before = snapshot(pg_role_conn)
    with pytest.raises(RuntimeError, match="abort"):
        with handle.task("maintenance") as tx:
            assert append(tx) == int(prior) + 1
            raise RuntimeError("abort")
    assert snapshot(pg_role_conn) == before and note_id() == int(prior) and not publications
    with handle.task("maintenance") as tx:
        committed = append(tx)
    assert committed == note_id() == int(prior) + 1
    assert publications == [(committed, committed)]
    assert event_import.carry_to_files(conn=None) == committed + 10000


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("lost_ack", [False, True])
def test_commit_exception_never_publishes(pg_store, pg_role_conn, publications, monkeypatch, lost_ack):
    with pytest.raises(RuntimeError, match="commit result"):
        with pg_store["service"].write.task("maintenance") as tx:
            assert append(tx) == 1
            conn = tx.cur.connection
            commit = type(conn).commit

            def fail(current):
                if current is not conn:
                    return commit(current)
                if lost_ack:
                    commit(current)
                raise RuntimeError("commit result unavailable")

            monkeypatch.setattr(type(conn), "commit", fail)
    assert snapshot(pg_role_conn)[1][0] == int(lost_ack)
    assert not publications and not note_id()


@pytest.mark.datastore_legacy_split
def test_duplicate_no_note(pg_store, publications):
    sid = uuid4()
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx, sid) == 1
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx, sid) is None
    assert publications == [(1, 1)]


@pytest.mark.datastore_legacy_split
def test_savepoint_restores_previous_intent(pg_store, publications):
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx) == 1
        with pytest.raises(ValueError):
            with tx.savepoint():
                assert append(tx) == 2
                raise ValueError
    assert publications == [(1, 1)] and note_id() == 1


@pytest.mark.datastore_legacy_split
def test_aborted_transaction_cannot_publish(pg_store, pg_role_conn, publications):
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx) == 1
        with pytest.raises(Exception):
            tx.cur.execute("SELECT 1/0")
    assert not snapshot(pg_role_conn)[0] and not publications and not note_id()


@pytest.mark.datastore_legacy_split
def test_committed_read_unavailable(pg_store, pg_role_conn, publications, monkeypatch):
    def unavailable(*args):
        raise OSError("read unavailable")
    monkeypatch.setattr(repo, "get_by_id", unavailable)
    ev = events.PgEventStore().write("auth.login", "hub", "hub", {"method": "local"})
    assert ev["id"] == snapshot(pg_role_conn)[1][0] == 1
    assert publications == [(1, 1)]
    assert event_import._read_db_high_note(events.EventStore()) == (1, 0, events.ZERO_HASH)

@pytest.mark.datastore_legacy_split
def test_queued_security_first(pg_store, pg_role_conn, publications):
    with pg_store["service"].write.task("maintenance") as tx:
        tx.event("auth.login", {"type": "hub"}, {"type": "hub"}, {"method": "local"})
    rows, head = snapshot(pg_role_conn)
    persisted = event_import._read_db_high_note(events.EventStore())
    print("queued committed", head, "persisted", persisted)
    assert publications == [(1, 1)] and head == (1, 1, rows[0][7]) == persisted


@pytest.mark.datastore_legacy_split
def test_separate_commits_share_throttle(pg_store, pg_role_conn, publications, monkeypatch):
    from types import SimpleNamespace

    now = [100.0]
    monkeypatch.setattr(repo, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx) == 1
    first = event_import._read_db_high_note(events.EventStore())
    assert first == snapshot(pg_role_conn)[1] == (1, 0, events.ZERO_HASH)
    now[0] += 1
    with pg_store["service"].write.task("maintenance") as tx:
        tx.event("auth.login", {"type": "hub"}, {"type": "hub"}, {"method": "local"})
    rows, head = snapshot(pg_role_conn)
    assert head == (2, 2, rows[1][7])
    assert event_import._read_db_high_note(events.EventStore()) == first
    now[0] += 9
    with pg_store["service"].write.task("maintenance") as tx:
        assert append(tx) == 3
    assert event_import._read_db_high_note(events.EventStore()) == snapshot(pg_role_conn)[1] == (3, 2, head[2])

@pytest.mark.datastore_legacy_split
def test_shared_connector_released_and_unknown_anchor(pg_store, pg_role_conn, publications, monkeypatch):
    from contextlib import contextmanager
    from spoolwarden.enterprise.store.pool import Store

    real = pg_store["service"]
    order = []

    class Shared:
        busy = False

        @contextmanager
        def connection(self):
            if self.busy:
                pytest.fail("reader acquired before writer released")
            role = "read" if order else "write"
            connector = real._read_connector if order else real._write_connector
            self.busy = True
            order.append(role)
            try:
                with connector.connection() as conn:
                    yield conn
            finally:
                self.busy = False
                order.append("released")

    connector = Shared()
    paired = Store(process="service", config=real.config, read_connector=connector, write_connector=connector)
    observed = []

    def unavailable(tx):
        observed.append(snapshot(pg_role_conn)[1])
        raise OSError("fresh chain unavailable")

    monkeypatch.setattr(repo, "chain_head", unavailable)
    with paired.write.task("maintenance") as tx:
        tx.event("auth.login", {"type": "hub"}, {"type": "hub"}, {"method": "local"})
    assert order == ["write", "released", "read", "released"]
    rows, head = snapshot(pg_role_conn)
    assert observed == [head] and head == (1, 1, rows[0][7])
    assert publications == [(1, 1)]
    assert event_import._read_db_high_note(events.EventStore()) == (1, 0, events.ZERO_HASH)
