import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from spoolwarden import datastore_mode as dm, events
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import event_import
from spoolwarden.enterprise.store.repos import events as repo

pytestmark = pytest.mark.datastore_legacy_split  # needs the PostgreSQL record, not HOME
LIMIT = 25  # seconds to wait for the other process before the test fails
ZERO = (0, 0, events.ZERO_HASH)  # the chain head of an empty journal: last id, chain id, hash


def write(service, name):
    with service.write.task("maintenance") as tx:
        tx.event("auth.login", {"type":"hub"}, {"type":"user", "id":name}, {"method":"local"})


def state(connect):
    with connect("postgres") as db:
        rows = db.execute("SELECT id,actor_id,written_by,encode(prev_hash,'hex'),encode(hash,'hex') "
                          "FROM audit.event ORDER BY id").fetchall()
        head = db.execute("SELECT last_id,chain_id,encode(chain_hash,'hex') FROM audit.chain_head WHERE singleton").fetchone()
    assert rows and head == (len(rows), len(rows), rows[-1][4])
    prior = ZERO[2]
    for i, row in enumerate(rows, 1):
        assert row[:4] == (i, ("older","newer")[i-1], "sw_service_w", prior)
        prior = row[4]
    return head


def note():
    return event_import._read_db_high_note(events.EventStore())


def _pipe_line(stream):
    # Windows select only accepts sockets. Bound the wait on both ends of the pipe.
    lines = queue.Queue()
    reader = threading.Thread(target=lambda: lines.put(stream.readline()), daemon=True)
    reader.start()
    return lines.get(timeout=LIMIT)


def child():
    if os.name == "nt":
        assert dm.record_path() == Path(os.environ["SPOOLWARDEN_TEST_DATASTORE_RECORD"])
        dm._WINDOWS_STATE = dm._read_uncached(dm.record_path())
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    original = events.EventStore.write_note
    def hold(self, name, element):
        if name == repo.DB_HIGH_NOTE:
            print(json.dumps([os.getpid(), element.attrib]), flush=True)
            try:
                release = _pipe_line(sys.stdin)
            except queue.Empty:
                os._exit(71)
            if release.strip() != "go":
                os._exit(71)
        return original(self, name, element)
    events.EventStore.write_note = hold
    try:
        write(store.get("service"), "older")
    finally:
        store.reset_for_tests()


def finish(case, connect, older, visible):
    newer = state(connect)
    assert newer[0] == 2
    final = note()
    carried = event_import.carry_to_files(conn=None)
    seed = events.EventStore().root / "chain-head.xml"
    anchor = ET.parse(seed).getroot().attrib if seed.exists() else None
    print(case, "PG", older, newer, "visible before release", visible,
          "reopened", final, "carry", carried, "seed", anchor, flush=True)
    assert state(connect) == newer and note() == final
    assert carried == final[0] + 10000
    assert (final[1], final[2]) in (ZERO[1:], older[1:], newer[1:]) and final[1] <= final[0]
    if final[1]:
        assert anchor and (int(anchor["id"]), anchor["hash"]) == final[1:]
    else:
        assert anchor is None
    if case == "before_read":
        assert visible == ZERO and final == (1, 0, ZERO[2])
    elif case == "reader_failure":
        assert visible == older and final == (2, *older[1:])
    else:
        assert visible == newer
        assert final == newer, "late older XML replacement regressed the already visible high-water note"


@pytest.mark.parametrize("case", ["before_read", "after_read", "reader_failure", "process"])
def test_order(case, pg_store, pg_role_conn, monkeypatch):
    service = pg_store["service"]
    repo.reset_high_note_throttle()
    clock = [100.0]
    monkeypatch.setattr(repo, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert note() == ZERO
    if case == "process":
        env = dict(os.environ)
        env["PYTHONPATH"] += os.pathsep + str(Path.cwd())
        executable = sys.executable
        if os.name == "nt" and sys.prefix != sys.base_prefix:
            # Use the same direct interpreter launch as multiprocessing.spawn.
            # A Windows venv redirector would own Popen.pid instead of the writer.
            env["__PYVENV_LAUNCHER__"] = executable
            executable = sys._base_executable
        command = [executable, "-u", "-c", "import runpy,sys;runpy.run_path(sys.argv[1])['child']()", __file__]
        p = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            line = _pipe_line(p.stdout)
            assert line, "child exited before publishing its pending note"
            pid, attrs = json.loads(line)
            assert pid == p.pid != os.getpid()
            older = state(pg_role_conn)
            assert (int(attrs["id"]), int(attrs["chain-id"]), attrs["hash"]) == older
            assert note() == ZERO
            write(service, "newer")
            visible = note()
            assert visible == state(pg_role_conn)
            out, _ = p.communicate("go\n", timeout=LIMIT)
            assert not out and p.returncode == 0
            print("reaped", pid, "parent", os.getpid())
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=LIMIT)
            p.stdin.close()
            p.stdout.close()
    elif case == "reader_failure":
        write(service, "older")
        older = state(pg_role_conn)
        visible = note()
        attempts = []
        def unavailable(tx):
            attempts.append(state(pg_role_conn))
            raise OSError("simulated unavailable reader")
        monkeypatch.setattr(repo, "chain_head", unavailable)
        clock[0] += 10
        write(service, "newer")
        assert attempts == [state(pg_role_conn)]
    else:
        arrived, release = threading.Event(), threading.Event()
        errors, marks = [], []
        def pause():
            arrived.set()
            if not release.wait(LIMIT):
                errors.append("release timeout")
        real_read, real_write = repo.chain_head, events.EventStore.write_note
        original_chain = service.write._committed_chain
        def gated_chain(last_id):
            if case == 'before_read' and threading.current_thread() is thread:
                pause()
            return original_chain(last_id)
        def read(tx):
            if case == "before_read" and threading.current_thread() is thread:
                head = real_read(tx)
                marks.append((head.last_id, head.chain_id, head.chain_hash.hex()))
                return head
            return real_read(tx)
        def replace(self, name, el):
            if name == repo.DB_HIGH_NOTE and case == "after_read" and threading.current_thread() is thread:
                marks.append((int(el.get("id")), int(el.get("chain-id")), el.get("hash")))
                pause()
            return real_write(self, name, el)
        def worker():
            try:
                write(service, "older")
            except BaseException as exc:
                errors.append(repr(exc))
        monkeypatch.setattr(service.write, '_committed_chain', gated_chain)
        monkeypatch.setattr(repo, 'chain_head', read)
        monkeypatch.setattr(events.EventStore, "write_note", replace)
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            assert arrived.wait(LIMIT), errors
            older = state(pg_role_conn)
            assert older[0] == 1 and note() == ZERO
            clock[0] += 1 if case == "before_read" else 10
            write(service, "newer")
            visible = note()
        finally:
            release.set()
            thread.join(LIMIT)
        assert not thread.is_alive() and not errors
        print("joined", marks)
        assert marks == [state(pg_role_conn) if case == "before_read" else older]
    finish(case, pg_role_conn, older, visible)

def test_preserve_newer_anchor_when_older_writer_has_higher_id(pg_store, pg_role_conn):
    # The third row is ordinary. The delayed input has the right last ID but a stale chain.
    repo.reset_high_note_throttle()
    svc = pg_store["service"]
    write(svc, "older")
    first = state(pg_role_conn)
    repo.reset_high_note_throttle()
    write(svc, "newer")
    second = state(pg_role_conn)
    assert note() == second
    with svc.write.task("maintenance") as tx:
        tx.event("hub.started", {"type":"hub"}, {"type":"hub"})
    with pg_role_conn("postgres") as db:
        third = db.execute("SELECT last_id,chain_id,encode(chain_hash,'hex') FROM audit.chain_head WHERE singleton").fetchone()
    assert third == (3, *second[1:])
    repo.reset_high_note_throttle()
    assert repo.write_db_high_note(3, chain_id=first[1], chain_hash_hex=first[2])
    assert note() == third


def test_older_anchor_cannot_replace_latest_after_restart(pg_store, pg_role_conn):
    repo.reset_high_note_throttle()
    svc = pg_store["service"]
    write(svc, "older")
    first = state(pg_role_conn)
    repo.reset_high_note_throttle()
    write(svc, "newer")
    second = state(pg_role_conn)
    assert note() == second
    repo.reset_high_note_throttle()
    assert repo.write_db_high_note(first[0], chain_id=first[1], chain_hash_hex=first[2])
    assert note() == second
    assert event_import.carry_to_files(conn=None) == 10002


def test_unreadable_existing_note_is_preserved(pg_store, pg_role_conn, monkeypatch):
    from spoolwarden.events import sqlite_backend

    repo.reset_high_note_throttle()
    svc = pg_store["service"]
    write(svc, "older")
    old = note()
    assert old == state(pg_role_conn)
    repo.reset_high_note_throttle()
    read = sqlite_backend._Dir.read_name
    failures = []

    def unavailable(self, name):
        if name == repo.DB_HIGH_NOTE:
            failures.append(name)
            raise PermissionError("read unavailable")
        return read(self, name)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_backend._Dir, "read_name", unavailable)
        write(svc, "newer")
    assert failures and note() == old
    assert state(pg_role_conn)[0] == 2
