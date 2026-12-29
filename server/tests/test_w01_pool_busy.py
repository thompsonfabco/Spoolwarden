"""Large print files and a frozen database server do not hold up the rest of the Hub (F62, F58)."""
import hashlib
import os
import random
import shutil
import signal
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden import config, moved_store
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import pool
from spoolwarden.enterprise.store.errors import CommitUnknown, StoreUnavailable
from spoolwarden.enterprise.store.repos import intake_state_c, production_uploads
from spoolwarden.plugins.print_management import artifact_store, dispatch, dispatch_ports as ports
from fakes.hub_settings import NATIVE
from test_print_management_ownership import _login
from test_print_management_uploads import declaration, uploads  # noqa: F401
from sw_disk import DISK
from sw_pg import _chown_postgres

pytestmark = [pytest.mark.datastore_legacy_split,  # config.json and the database both hold settings here
              pytest.mark.skipif(sys.platform != "linux", reason="upload intake runs only on Linux")]
MIB = 1024 * 1024  # bytes in one upload chunk
LARGE_MIB = 500    # size of each large file, near the 512 MiB limit
CALL_LIMIT = 5.0   # most seconds another request may take while large files are finalized
FROZEN_LIMIT = 25.0  # most seconds a request may take when the database server is frozen
BACK_LIMIT = 15.0  # most seconds after the server goes on until requests succeed again
COMMIT_SHORTENED = 6.0  # seconds the commit limit is shortened to where the server stays silent


def _move_to_database(request):
    """The Hub in database mode, with this test's settings stored there."""
    request.getfixturevalue("moved_pg")
    settings = {**NATIVE, "modules": {"server": True, "enterprise": True, "print_management": True},
                "print_management": {"profile": "manual_core"}}
    with moved_store.write() as tx:
        intake_state_c.save(tx, config.SETTINGS_DOCUMENT, config.split_bootstrap(settings)[1])


def _small_file(call, token, data=b"; small\n"):
    made = call(token, "POST", "uploads", json=declaration(data))
    assert made.status_code == 201, made.text
    ident = made.json()["upload_id"]
    assert call(token, "PUT", f"uploads/{ident}/chunks", content=data,
                headers={"Upload-Offset": "0"}).status_code == 200
    return ident


def _gcode_block():
    """One chunk of G-code moves."""
    rng, out = random.Random(1), bytearray()
    while len(out) < MIB - 64:
        out += b"G1 X%.3f Y%.3f E%.5f\n" % (rng.random() * 200, rng.random() * 200, rng.random())
    return bytes(out + b";" + b"x" * (MIB - len(out) - 2) + b"\n")


@pytest.fixture
def disk_tablespace(pg_cluster):
    """A folder on the disk and a tablespace in it, as (folder, tablespace name). The large files and their copies
    take about 8 GiB, more than a run on a ram disk has."""
    import psycopg

    # testenv.sh names the run's folder on the disk; without it, the system's temp folder that is on the disk
    folder = Path(tempfile.mkdtemp(prefix="sw-poolbusy-", dir=os.environ.get("SPOOLWARDEN_TEST_DISK", DISK)))
    name = "sw_disk"  # the tablespace; each worker has a cluster of its own
    lease = None  # held while the folder is used: tools/testenv.sh removes an old sw-poolbusy-* folder whose lease is free
    try:
        if os.name == "posix":
            import fcntl

            lease = open(folder / ".lease", "w")
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (folder / name).mkdir()
        if pg_cluster.run_as:
            folder.chmod(0o711)
            _chown_postgres(folder / name)
        with psycopg.connect(pg_cluster.conninfo(), autocommit=True) as conn:
            conn.execute(f"CREATE TABLESPACE {name} LOCATION '{folder / name}'")
        try:
            yield folder, name
        finally:
            with psycopg.connect(pg_cluster.conninfo(), autocommit=True) as conn:
                conn.execute(f"DROP TABLESPACE {name}")
    finally:
        if lease:
            lease.close()
        shutil.rmtree(folder)


@pytest.fixture
def database_on_disk(disk_tablespace, pg_cluster, pg_db):
    """This test's database moved to the disk, before anything connects to it. Gives the folder on the disk."""
    import psycopg

    folder, name = disk_tablespace
    with psycopg.connect(pg_cluster.conninfo(), autocommit=True) as conn:
        conn.execute(f'ALTER DATABASE "{pg_db}" SET TABLESPACE {name}')
    return folder


@pytest.mark.parametrize("files", [4, 8])
def test_large_finalizes_leave_room_for_other_requests(database_on_disk, uploads, request, monkeypatch, files):
    call, db, alice, bob, _viewer = uploads
    # the scratch copies, and the free space an upload is admitted by, are the state folder's
    state = database_on_disk / "state"  # this test's state folder, moved to the disk
    shutil.copytree(config.paths().state, state)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(state))
    _move_to_database(request)
    with db.transaction(), db.cursor() as cur:
        carol = _login(cur, "upload-carol", "operator")[1]
    small = call(carol, "POST", f"uploads/{_small_file(call, carol)}/finalize").json()["artifact_id"]

    block = _gcode_block()
    large, digests = [], set()  # (uploader, upload id) and content digest of each large file
    for number in range(files):
        token = (alice, bob)[number % 2]
        first = b"; file %d\n" % number
        first += block[len(first):]
        digest = hashlib.sha256(first)
        for _ in range(LARGE_MIB - 1):
            digest.update(block)
        made = call(token, "POST", "uploads", json={"filename": "large.gcode", "size": LARGE_MIB * MIB,
                                                    "sha256": digest.hexdigest()})
        assert made.status_code == 201, made.text
        ident = made.json()["upload_id"]
        with db.transaction(), db.cursor() as cur:
            cur.execute("INSERT INTO production.upload_chunk(upload_id,chunk_offset,data,chunk_sha256) "
                        "VALUES(%s,0,%s,%s)", (ident, first, hashlib.sha256(first).hexdigest()))
            cur.execute("INSERT INTO production.upload_chunk(upload_id,chunk_offset,data,chunk_sha256) "
                        "SELECT %s,n*%s::bigint,%s,%s FROM generate_series(1,%s) n",
                        (ident, MIB, block, hashlib.sha256(block).hexdigest(), LARGE_MIB - 1))
            cur.execute("UPDATE production.upload_session SET received=byte_length WHERE upload_id=%s", (ident,))
        large.append((token, ident))
        digests.add(digest.hexdigest())

    done = threading.Event()  # set when every large file is finalized
    calls = []                # (seconds, status, expected status, kind, body) of each other request

    def finish(item):
        token, ident = item
        while True:
            reply = call(token, "POST", f"uploads/{ident}/finalize")
            if reply.status_code != 429:    # no free parser slot: the client sends it again
                return reply
            time.sleep(1)

    def other(kind):
        while not done.is_set() or len(calls) < 100:
            start, expected = time.monotonic(), 200
            if kind == 0:  # an uploader's own session, while its files are being finalized
                reply, expected = call(alice, "GET", "artifacts/" + small), 404
            elif kind == 1:
                reply = call(carol, "GET", f"artifacts/{small}/download")
            elif kind == 2:
                reply = call(carol, "POST", "uploads", json={"filename": "w.gcode", "size": 4, "sha256": "0" * 64})
                expected = 201
                if reply.status_code == 201:    # two calls, each timed by itself
                    calls.append((time.monotonic() - start, 201, expected, kind, reply.text[:150]))
                    start = time.monotonic()
                    reply = call(carol, "POST", f"uploads/{reply.json()['upload_id']}/finalize",
                                 json={"cancel": True})
                    expected = 200
            else:
                reply = call(carol, "GET", "artifacts/" + small)
            calls.append((time.monotonic() - start, reply.status_code, expected, kind, reply.text[:150]))
            time.sleep(0.2)

    with ThreadPoolExecutor(max_workers=files + 4) as runner:
        others = [runner.submit(other, kind) for kind in range(4)]
        try:
            replies = list(runner.map(finish, large))
        finally:
            done.set()
        for job in others:
            job.result()

    refused = [row for row in calls if row[1] != row[2]]
    print("CALLS", len(calls), "slowest", round(max(row[0] for row in calls), 3), "refused", len(refused))
    assert not refused, refused[:5]
    assert max(row[0] for row in calls) < CALL_LIMIT, sorted(calls, reverse=True)[:8]
    assert [reply.status_code for reply in replies] == [200] * files, [reply.text for reply in replies]
    assert len({reply.json()["artifact_id"] for reply in replies}) == files
    stored = db.execute("SELECT b.digest,b.byte_length,b.chunk_count,"
                        "(SELECT count(*) FROM production.artifact_chunk c WHERE c.digest=b.digest) "
                        "FROM production.artifact_blob b WHERE b.byte_length=%s", (LARGE_MIB * MIB,)).fetchall()
    assert sorted(stored) == sorted((digest, LARGE_MIB * MIB, LARGE_MIB, LARGE_MIB) for digest in digests)


def test_every_holder_of_a_whole_file_waits_its_turn(uploads, request, monkeypatch):
    """With every turn taken, the other places that hold a transaction for a whole file do not open one."""
    call, _db, alice, _bob, _viewer = uploads
    _move_to_database(request)
    data = b"; held\n"
    artifact = call(alice, "POST", f"uploads/{_small_file(call, alice, data)}/finalize").json()["artifact_id"]
    pending = _small_file(call, alice, b"; pending\n")
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(artifact_store, "_LARGE_WAIT", 0.2)
    monkeypatch.setattr(artifact_store, "_LARGE_BYTES", 0)    # these small files count as large
    with artifact_store.large_turn(1), artifact_store.large_turn(1):
        assert call(alice, "GET", f"artifacts/{artifact}/download").status_code == 503
        assert call(alice, "POST", f"uploads/{pending}/finalize").status_code == 503
        with pytest.raises(ports.PreSendAborted):
            dispatch._open_artifact(digest, len(data))
    assert call(alice, "GET", f"artifacts/{artifact}/download").content == data
    assert call(alice, "POST", f"uploads/{pending}/finalize").status_code == 200
    with dispatch._open_artifact(digest, len(data)) as stream:
        assert stream.read() == data


def test_file_mode_publish_waits_its_turn(uploads, monkeypatch):
    call, _db, alice, _bob, _viewer = uploads
    pending = _small_file(call, alice)
    monkeypatch.setattr(artifact_store, "_LARGE_WAIT", 0.2)
    monkeypatch.setattr(artifact_store, "_LARGE_BYTES", 0)
    with artifact_store.large_turn(1), artifact_store.large_turn(1):
        assert call(alice, "POST", f"uploads/{pending}/finalize").status_code == 503
    assert call(alice, "POST", f"uploads/{pending}/finalize").status_code == 200


def _children(parent):
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with suppress(OSError):
                if int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1]) == parent:
                    yield int(entry.name)


@pytest.fixture
def frozen(pg_store, pg_cluster):
    """`freeze()` stops every process of the database server with SIGSTOP; `thaw()` lets them go on. Thawed at the end
    of the test in any case."""
    stopped = []  # the pids stopped, postmaster first

    def freeze():
        postmaster = int((pg_cluster.data_dir / "postmaster.pid").read_text().split()[0])
        os.kill(postmaster, signal.SIGSTOP)
        stopped.append(postmaster)
        for child in _children(postmaster):
            with suppress(ProcessLookupError):
                os.kill(child, signal.SIGSTOP)
                stopped.append(child)

    def thaw():
        while stopped:
            with suppress(ProcessLookupError):
                os.kill(stopped.pop(), signal.SIGCONT)

    try:
        yield freeze, thaw, stopped
    finally:
        thaw()


@pytest.fixture
def sent(monkeypatch, frozen):
    """Every statement's connection, and whether the server was frozen when it was sent."""
    import psycopg

    _freeze, _thaw, stopped = frozen
    rows, execute = [], psycopg.Cursor.execute

    def recording(self, query, *args, **kwargs):
        rows.append((self.connection, bool(stopped)))
        return execute(self, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", recording)
    return rows


def _timed(action):
    """Run `action` on a thread of its own, so that a wait with no end fails the test instead of hanging it."""
    result = []  # [seconds, value or exception]

    def run():
        start = time.monotonic()
        try:
            value = action()
        except Exception as exc:  # noqa: BLE001 - the test asserts on it
            value = exc
        result.extend((time.monotonic() - start, value))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def _ended(thread, result, thaw):
    thread.join(FROZEN_LIMIT)
    if thread.is_alive():
        thaw()
        thread.join(30)
        pytest.fail(f"still waiting for the frozen server after {FROZEN_LIMIT:g} seconds")
    return result


def _full_service(call, token):
    deadline = time.monotonic() + BACK_LIMIT
    while True:
        ident = call(token, "POST", "uploads", json=declaration(b"; again\n"))
        if ident.status_code == 201:
            assert call(token, "POST", f"uploads/{ident.json()['upload_id']}/finalize",
                        json={"cancel": True}).status_code == 200
            return
        assert time.monotonic() < deadline, ident.text
        time.sleep(0.5)


def _no_old_connection_used_again(sent):
    """A connection that sent something into the frozen server is closed, and nothing is sent on it afterwards."""
    given_up = {conn for conn, was_frozen in sent if was_frozen}
    assert given_up
    last = max(i for i, (_conn, was_frozen) in enumerate(sent) if was_frozen)
    assert all(conn.closed for conn in given_up)
    assert not [conn for conn, _was_frozen in sent[last + 1:] if conn in given_up]


def test_server_frozen_before_a_checkout(uploads, frozen, sent):
    call, _db, alice, _bob, _viewer = uploads
    freeze, thaw, _stopped = frozen
    with ThreadPoolExecutor(max_workers=4) as runner:    # leave idle connections in the pools
        list(runner.map(lambda _: _full_service(call, alice), range(4)))
    freeze()
    waits = [_timed(lambda: call(alice, "POST", "uploads", json=declaration(b"; frozen\n"))) for _ in range(6)]
    for thread, result in waits:
        seconds, reply = _ended(thread, result, thaw)
        assert seconds < FROZEN_LIMIT and reply.status_code == 503, (seconds, reply)
    thaw()
    _full_service(call, alice)
    _no_old_connection_used_again(sent)


def test_server_frozen_in_a_statement(uploads, frozen, sent):
    call, _db, alice, _bob, _viewer = uploads
    freeze, thaw, _stopped = frozen
    running = threading.Event()  # set once the slow statement's transaction is open

    def statement():
        with store.get("service").write.task("production_dispatch") as tx:
            running.set()
            tx.cur.execute("SELECT pg_sleep(3)")

    thread, result = _timed(statement)
    assert running.wait(10)
    time.sleep(0.5)
    freeze()
    sent.append((sent[-1][0], True))    # the statement under way went into the frozen server
    seconds, error = _ended(thread, result, thaw)
    assert seconds < FROZEN_LIMIT and isinstance(error, StoreUnavailable), (seconds, error)
    thaw()
    _full_service(call, alice)
    _no_old_connection_used_again(sent)


def test_server_frozen_in_a_commit(uploads, frozen, sent, monkeypatch, caplog):
    import psycopg

    monkeypatch.setattr(pool, "ANSWER_WITHIN", 2.0)    # the commit has its own, longer limit
    monkeypatch.setattr(pool, "COMMIT_WITHIN", COMMIT_SHORTENED)
    call, db, alice, _bob, _viewer = uploads
    freeze, thaw, _stopped = frozen
    creating = set()  # connections that have the upload's insert uncommitted
    froze = []        # set once: only the first such commit freezes the server
    execute, commit = psycopg.Cursor.execute, psycopg.Connection.commit

    def noting(self, query, *args, **kwargs):
        if "production_upload_create" in str(query):
            creating.add(self.connection)
        return execute(self, query, *args, **kwargs)

    def freezing(self):
        if self in creating and not froze:
            froze.append(True)
            freeze()
            sent.append((self, True))
        return commit(self)

    monkeypatch.setattr(psycopg.Cursor, "execute", noting)
    monkeypatch.setattr(psycopg.Connection, "commit", freezing)
    data = b"; once\n"
    thread, result = _timed(lambda: call(alice, "POST", "uploads", json=declaration(data)))
    seconds, reply = _ended(thread, result, thaw)
    assert COMMIT_SHORTENED <= seconds < FROZEN_LIMIT, (seconds, reply)
    _told_unconfirmed(reply)
    assert "may have been stored" in caplog.text
    thaw()
    assert len(froze) == 1
    deadline = time.monotonic() + BACK_LIMIT    # the pool replaces the closed connection on its own thread
    while store.get("service").write._connector.stats()["used"]:
        assert time.monotonic() < deadline, "a connection stayed taken"
        time.sleep(0.1)
    _full_service(call, alice)
    _no_old_connection_used_again(sent)
    time.sleep(1)    # the server has by now done with the commit that was waiting in its socket
    rows = db.execute("SELECT count(*) FROM production.upload_session WHERE digest=%s",
                      (hashlib.sha256(data).hexdigest(),)).fetchone()[0]
    assert rows <= 1


def _told_unconfirmed(reply):
    body = reply.json()
    assert (reply.status_code, body["error"], body["code"]) == (500, "ent_db_unconfirmed", "ent_db_unconfirmed"), body
    assert "may have been stored" in body["message"] and "retry-after" not in reply.headers, body


@pytest.fixture
def stalled_commits(pg_cluster, pg_db):
    """`stall(seconds)`: commits wait, the server silent, for a standby that does not exist, until `seconds` are over."""
    import psycopg

    admin = psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True)
    lock = threading.Lock()  # guards admin, which the timer's thread uses too
    timers = []              # the release of each stall

    def settings(*statements):
        with lock:
            for statement in statements:
                admin.execute(statement)
            admin.execute("SELECT pg_reload_conf()")

    def release():
        settings("ALTER SYSTEM RESET synchronous_standby_names", "ALTER SYSTEM RESET synchronous_commit")

    def stall(seconds):
        settings("ALTER SYSTEM SET synchronous_standby_names = 'nobody'", "ALTER SYSTEM SET synchronous_commit = 'on'")
        time.sleep(0.5)    # until the reload has reached the server's processes
        timers.append(threading.Timer(seconds, release))
        timers[-1].start()

    try:
        yield stall
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        release()
        admin.close()


@pytest.mark.parametrize("seconds", [12, 45])
def test_a_slow_commit_is_waited_for(uploads, stalled_commits, monkeypatch, seconds):
    import psycopg

    call, db, alice, _bob, _viewer = uploads
    creating = set()  # connections that have the upload's insert uncommitted
    stalled = []      # set once: only the first such commit is slow
    execute, commit = psycopg.Cursor.execute, psycopg.Connection.commit

    def noting(self, query, *args, **kwargs):
        if "production_upload_create" in str(query):
            creating.add(self.connection)
        return execute(self, query, *args, **kwargs)

    def stalling(self):
        if self in creating and not stalled:
            stalled.append(True)
            stalled_commits(seconds)
        return commit(self)

    monkeypatch.setattr(psycopg.Cursor, "execute", noting)
    monkeypatch.setattr(psycopg.Connection, "commit", stalling)
    data = b"; slow disk\n"
    start = time.monotonic()
    reply = call(alice, "POST", "uploads", json=declaration(data))
    assert reply.status_code == 201, reply.text
    assert stalled and time.monotonic() - start >= seconds
    rows = db.execute("SELECT count(*) FROM production.upload_session WHERE digest=%s",
                      (hashlib.sha256(data).hexdigest(),)).fetchone()[0]
    assert rows == 1


@pytest.fixture
def logged_blocks(pg_cluster, pg_db):
    """Lets the service's write role log a message, so a transaction block of it has something for its commit to wait for."""
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:    # this database only
        # every form this server has: PostgreSQL 16 has three arguments, 17 added a fourth
        for (signature,) in admin.execute("SELECT oid::regprocedure::text FROM pg_proc "
                                          "WHERE proname = 'pg_logical_emit_message'").fetchall():
            admin.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO PUBLIC")


def test_a_slow_commit_of_a_transaction_block_is_waited_for(pg_store, logged_blocks, stalled_commits, monkeypatch):
    monkeypatch.setattr(pool, "ANSWER_WITHIN", 1.0)
    with store.get("service").write._connector.connection() as conn:
        start = time.monotonic()
        with conn.transaction():
            conn.execute("SELECT pg_logical_emit_message(true, 'sw', 'x')")    # only a commit that logged waits
            stalled_commits(3)
        assert time.monotonic() - start >= 3 and not conn.closed


def test_a_connection_lost_in_a_commit_is_told_as_unknown(pg_store, pg_cluster, pg_db, logged_blocks, stalled_commits):
    import psycopg

    def end(pid):
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:    # ends it
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))

    with pytest.raises(CommitUnknown):
        with store.get("service").write._connector.connection() as conn:
            ending = threading.Timer(1.5, end, (conn.info.backend_pid,))    # while the commit waits
            with conn.transaction():
                conn.execute("SELECT pg_logical_emit_message(true, 'sw', 'x')")
                stalled_commits(30)
                ending.start()
    ending.join()


def _trickle(pauses):
    """A query whose rows, each larger than the server's send buffer, leave it one by one after `pauses` seconds."""
    return ("SELECT repeat('x', 100000), pg_sleep(pause) FROM unnest(%s::float8[]) AS pause", (pauses,))


def test_the_limit_counts_silence_not_the_whole_answer(pg_store, monkeypatch):
    monkeypatch.setattr(pool, "ANSWER_WITHIN", 1.5)
    write = store.get("service").write
    start = time.monotonic()
    with write.task("production_dispatch") as tx:
        assert len(tx.cur.execute(*_trickle([0.5] * 7)).fetchall()) == 7
    assert time.monotonic() - start >= 3.5
    start = time.monotonic()
    with pytest.raises(StoreUnavailable):
        with write.task("production_dispatch") as tx:
            tx.cur.execute(*_trickle([0.2, 0.2, 4.0, 0.2])).fetchall()
    assert time.monotonic() - start < 3.5


class _SlowPublish:
    """A transaction whose publish statement takes `seconds`."""

    def __init__(self, tx, seconds):
        self.cur, self._tx, self._seconds = self, tx, seconds  # its own cursor over the real transaction

    @property
    def connection(self):
        return self._tx.cur.connection

    def execute(self, query, params=None):
        if "production_upload_publish" in query:
            query, params = "SELECT pg_sleep(%s)", (self._seconds,)
        self._tx.cur.execute(query, params)

    def fetchone(self):
        return self._tx.cur.fetchone()


def test_a_publish_may_be_slow_and_only_the_publish(pg_store, monkeypatch):
    monkeypatch.setattr(pool, "ANSWER_WITHIN", 2.0)
    write = store.get("service").write
    with write.task("production_dispatch") as tx:
        production_uploads.publish(_SlowPublish(tx, 4), None, 8)
    start = time.monotonic()
    with pytest.raises(StoreUnavailable):    # the next checkout has the ordinary limit again
        with write.task("production_dispatch") as tx:
            tx.cur.execute("SELECT pg_sleep(4)")
    assert time.monotonic() - start < 3.5
    with write.task("production_dispatch") as tx:
        assert tx.cur.execute("SELECT 1").fetchone() == (1,)
