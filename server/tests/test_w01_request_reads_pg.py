"""In ENTERPRISE_PG a request asks each thing once: the connection checkouts of a request are pinned, a device request
that only reads takes no table lock, and a changed database is still refused."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import selectors
import shutil
import socket
import struct
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
import sw_pg

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import datastore_mode as dm
from spoolwarden import alerts, config, library, modules, moved_store, pairing
from spoolwarden.enterprise.store.errors import Unreachable

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the host record and the certificate are Linux's")  # Linux only

LOCK = "LOCK TABLE devices.paired_device IN SHARE ROW EXCLUSIVE MODE"  # what a pairing writer holds
# checkouts one request may take, with room for one more than measured when the pin was set
MOST = {"/api/info": 4, "/api/alerts": 6}
HEALTH_MOST = 24  # /api/health with these modules on: exactly the measured count, no room (64 when every read took its own)
CHECKED_MODULES = ("enterprise", "server", "printers", "presets", "library", "web", "print_management", "station",
                   "local_intake", "ai_intake")  # the modules that add rows to /api/health


@pytest.fixture
def hub(request, monkeypatch, tmp_path):
    """A Hub in ENTERPRISE_PG with one paired, claimed phone: (app client, its token)."""
    from starlette.testclient import TestClient

    from spoolwarden import api
    from spoolwarden.cli import cmd_certs

    for name in ("ETC", "STATE", "WEB_STATE", "BACKUPS"):
        folder = tmp_path / name.lower()
        folder.mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(folder))
    stores = request.getfixturevalue("moved_pg")
    assert cmd_certs.cmd_cert() == 0     # pairing needs the Hub's certificate
    token = pairing.issue("test phone").token
    assert pairing.check(token)          # the first use claims it
    client = TestClient(api.create_app(), base_url="http://localhost")
    return client, token, stores


@pytest.fixture
def counted(monkeypatch):
    """What was asked of the database since `clear()`: every checkout and every statement."""
    import psycopg
    import psycopg_pool

    seen = {"checkouts": [], "statements": []}  # pool names, and SQL texts
    take, run = psycopg_pool.ConnectionPool.getconn, psycopg.Cursor.execute

    def getconn(pool, *args, **kwargs):
        seen["checkouts"].append(pool.name)
        return take(pool, *args, **kwargs)

    def execute(cursor, query, *args, **kwargs):
        seen["statements"].append(str(query))
        return run(cursor, query, *args, **kwargs)

    monkeypatch.setattr(psycopg_pool.ConnectionPool, "getconn", getconn)
    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    return seen


def _clear(seen) -> None:
    for kept in seen.values():
        kept.clear()


def _one_connection(handle, request) -> None:
    """Leave the handle's pool one connection to lend: the test holds every other one until it ends."""
    for _ in range(handle._connector._spec.max_size - 1):
        held = handle._connector.connection()
        held.__enter__()
        request.addfinalizer(functools.partial(held.__exit__, None, None, None))


def _get(client, token, path):
    return client.get(path, headers={"Authorization": f"Bearer {token}"})


def test_a_request_takes_few_checkouts_and_no_lock(hub, counted):
    client, token, _stores = hub
    for path, most in MOST.items():
        assert _get(client, token, path).status_code == 200, path     # warm: new connections ask their identity
        _clear(counted)
        assert _get(client, token, path).status_code == 200, path
        print("COUNT", path, len(counted["checkouts"]), len(counted["statements"]))
        assert len(counted["checkouts"]) <= most, (path, counted["checkouts"])
        assert not [s for s in counted["statements"] if "LOCK TABLE" in s], path
        # the database is asked who it is by the checkout's own statement, never by one of its own
        assert all("restore_pending" in s for s in counted["statements"] if "current_database" in s), path


def _stored_catalog_with_skipped_entries() -> None:
    """A downloaded catalog whose index says it left an entry out: the Checks read the index again for that."""
    raw = json.dumps({"schema_version": library.SCHEMA_VERSION, "library_version": 1, "count": 0, "entries": [],
                      "skipped": {"entries": 1}}).encode()
    name = "1-20261226T000000Z"
    with moved_store.write() as tx:
        library._put_version(tx, name, 1, raw, {})
        library._write_state("current.json", {"dir": name, "version": 1, "at": 1.0,
                                              "index_sha256": hashlib.sha256(raw).hexdigest()}, tx)


def test_the_checks_answer_reads_what_belongs_together_on_one_checkout(hub, counted):
    client, token, _stores = hub
    cfg = config.load()
    cfg["modules"] = modules.module_map(modules.enabled(cfg) | set(CHECKED_MODULES), cfg)    # every group of rows
    config.save(cfg)
    _stored_catalog_with_skipped_entries()
    assert _get(client, token, "/api/health").status_code == 200     # warm, as above
    _clear(counted)
    answer = _get(client, token, "/api/health")
    assert answer.status_code == 200
    keys = {row["key"] for row in answer.json()["checks"]}
    assert "hub.checks" not in keys and "hub.enterprise-db" in keys, keys     # the rows were collected
    print("COUNT", "/api/health", len(counted["checkouts"]), len(counted["statements"]))
    assert len(counted["checkouts"]) <= HEALTH_MOST, counted["checkouts"]


def test_no_connection_is_held_while_the_disks_are_measured(hub, monkeypatch):
    client, token, stores = hub
    pool = stores["service"].read._connector
    held, measure = [], shutil.disk_usage  # connections out at each measurement; the real call

    def disk_usage(path):
        held.append(pool._taken)
        return measure(path)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    answer = _get(client, token, "/api/health")
    assert "hub.storage" in {row["key"] for row in answer.json()["checks"]}
    assert held and not any(held), held


def test_a_save_inside_asked_once_leaves_no_old_settings(hub):
    before = config.load()
    with config.asked_once():
        assert config.load()["server_name"] == before["server_name"]
        config.save({**before, "server_name": "renamed hub"})
        assert config.load()["server_name"] == "renamed hub"


def test_the_catalog_index_is_parsed_with_no_connection_held(hub, monkeypatch):
    _client, _token, stores = hub
    pool = stores["service"].read._connector
    _stored_catalog_with_skipped_entries()
    assert library.status()["skipped"]     # warm: the parsed library is kept, the skipped text is read each time
    held, parse = [], json.loads  # connections out at each parse of the index; the real call

    def loads(text, *args, **kwargs):
        if isinstance(text, str) and '"library_version"' in text:
            held.append(pool._taken)
        return parse(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)
    assert library.status()["skipped"]
    assert held and not any(held), held


def test_the_hub_id_is_read_without_a_write(hub, counted):
    first = pairing.hub_id()
    _clear(counted)
    assert pairing.hub_id() == first
    assert len(counted["checkouts"]) == 1, counted["checkouts"]
    assert not [s for s in counted["statements"] if "set_config" in s]     # no task context: no write transaction


def test_more_requests_than_the_pool_holds_all_answer(hub):
    client, token, stores = hub
    stores["service"].read._connector._pool.resize(1, 1)    # one read connection: a nested checkout would never come
    paths = list(MOST) * 12
    with ThreadPoolExecutor(max_workers=12) as threads:
        answers = list(threads.map(lambda path: _get(client, token, path).status_code, paths))
    assert answers == [200] * len(paths)


def test_a_reading_device_waits_for_no_writer_and_a_writer_still_does(hub, pg_cluster, pg_db):
    import psycopg

    _client, token, _stores = hub
    device = pairing.check(token)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as writer:
        writer.execute(LOCK)
        with ThreadPoolExecutor(max_workers=2) as threads:
            def read_all():
                with pairing.one_request():    # a GET: only there is a device's token checked without the lock
                    return (pairing.check(token), [d["id"] for d in pairing.devices()], pairing.role_of(device),
                            pairing.station_info())

            reads = threads.submit(read_all)
            assert reads.result(timeout=3) == (device, [device], None, None)
            revoke = threads.submit(pairing.revoke, device)
            with pytest.raises(TimeoutError):
                revoke.result(timeout=1)
            writer.rollback()
            assert revoke.result(timeout=20)
    assert pairing.check(token) is None


def test_the_shared_read_gives_its_connection_back_for_any_other_checkout(hub, counted):
    _client, _token, stores = hub
    service = stores["service"]
    service.read._connector._pool.resize(1, 1)
    _clear(counted)
    with moved_store.shared():
        with moved_store.read() as first:
            one = first.cur.execute("SELECT pg_catalog.pg_backend_pid()").fetchone()[0]
        with moved_store.read() as second:
            assert second is first
        assert len(counted["checkouts"]) == 1
        with service.read.plain() as other:     # would time out if the shared read still held the one connection
            assert other.cur.execute("SELECT pg_catalog.pg_backend_pid()").fetchone()[0] == one
        with moved_store.read() as third:
            assert third is not first
    assert not service.read._connector._taken


def test_a_write_inside_a_shared_read_is_seen_by_the_next_read(hub):
    pairing.hub_id()
    table = moved_store.forms().Records("devices.hub", ("singleton",))
    with moved_store.shared():
        with moved_store.read() as tx:
            before = table.get(tx, True)
        with moved_store.write() as tx:
            assert tx is not None
            tx.cur.execute("UPDATE devices.hub SET hub_id = %s", ("f" * 32,))
        with moved_store.read() as tx:
            assert table.get(tx, True)["hub_id"] == "f" * 32 != before["hub_id"]


def test_a_failed_statement_does_not_poison_the_shared_read(hub):
    with moved_store.shared():
        with pytest.raises(Exception), moved_store.read() as tx:
            tx.cur.execute("SELECT * FROM devices.no_such_table")
        with moved_store.read() as tx:
            assert tx.cur.execute("SELECT 1").fetchone()[0] == 1


def test_a_database_that_changed_is_still_refused_on_a_kept_connection(hub, pg_cluster, pg_db, request):
    import psycopg

    _client, _token, stores = hub
    handle = stores["service"].read
    _one_connection(handle, request)

    record = dm.read_mode().record
    with dm.record_lock():
        dm.write_record(replace(record, epoch=record.epoch + 1))     # the database is now behind the host's record
    with pytest.raises(dm.DatastoreRefused) as refused, handle.plain():
        pass
    assert refused.value.reason == "stale_dataset"
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:
        admin.execute("UPDATE sw_meta.datastore_singleton SET epoch = %s, cutover_id = 'other'", (record.epoch + 1,))
        with pytest.raises(dm.DatastoreRefused) as refused, handle.plain():
            pass
        assert refused.value.reason == "identity_mismatch"
        admin.execute("UPDATE sw_meta.datastore_singleton SET cutover_id = %s", (record.cutover_id,))
        with handle.plain():
            pass


def test_a_role_refused_the_cluster_name_is_still_checked_in_one_statement(hub, counted, pg_cluster, pg_db, request):
    import psycopg

    _client, _token, stores = hub
    handle = stores["service"].read
    _one_connection(handle, request)
    function = "FUNCTION pg_catalog.pg_control_system()"  # its grants are this database's own

    def checkout() -> list:
        _clear(counted)
        with handle.plain():
            pass
        return list(counted["statements"])

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:
        admin.execute(f"REVOKE EXECUTE ON {function} FROM PUBLIC")
        checkout()
        [one] = checkout()
        assert "current_database" in one and "system_identifier" not in one
        admin.execute(f"GRANT EXECUTE ON {function} TO PUBLIC")
        checkout()
        [one] = checkout()
        assert "system_identifier" in one


class _Pooler:
    """A relay on a Unix socket of its own whose database can be moved under an open client connection, as a pooler's
    alias is. The cluster trusts its socket, so a new server connection needs no password."""

    def __init__(self, cluster, folder: str) -> None:
        self.database = None    # the database every connection goes to from its next message; None: the one asked for
        self._server_path = f"{cluster.socket_dir}/.s.PGSQL.{cluster.port}"  # the cluster's socket
        self._listener = socket.socket(socket.AF_UNIX)
        self._listener.bind(f"{folder}/.s.PGSQL.{cluster.port}")
        self._listener.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._listener.close()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = self._listener.accept()
                threading.Thread(target=self._relay, args=(client,), daemon=True).start()

    def _dial(self, startup: bytes, database):
        server = socket.socket(socket.AF_UNIX)
        server.connect(self._server_path)
        if database is not None:
            words = startup[8:].split(b"\0")[:-2]
            params = dict(zip(words[::2], words[1::2]))
            params[b"database"] = database.encode()
            body = startup[4:8] + b"".join(k + b"\0" + v + b"\0" for k, v in params.items()) + b"\0"
            startup = struct.pack("!I", len(body) + 4) + body
        server.sendall(startup)
        return server

    def _relay(self, client) -> None:
        startup = client.recv(65536)
        server, at = self._dial(startup, self.database), self.database
        with client, contextlib.suppress(OSError), selectors.DefaultSelector() as ready:
            ready.register(client, selectors.EVENT_READ, "client")
            ready.register(server, selectors.EVENT_READ, "server")
            while True:
                for key, _ in ready.select():
                    data = key.fileobj.recv(65536)
                    if not data:
                        return
                    if key.data == "server":
                        client.sendall(data)
                        continue
                    if at != self.database:    # moved: the new server's greeting is not the client's to see
                        ready.unregister(server)
                        server.close()
                        server, at = self._dial(startup, self.database), self.database
                        with server.makefile("rb", buffering=0) as greeting:
                            kind = b""
                            while kind != b"Z":
                                head = greeting.read(5)
                                if len(head) < 5:    # the server refused, as when the copy is already dropped
                                    return
                                kind, size = struct.unpack("!cI", head)
                                greeting.read(size - 4)
                        ready.register(server, selectors.EVENT_READ, "server")
                    server.sendall(data)


@pytest.fixture
def moved_to_a_copy(hub, pg_cluster, pg_db):
    """The Hub's stores behind a `_Pooler`, and a copy of its database with the same cutover row: (pooler, stores'
    service handle, the copy's name)."""
    import psycopg

    from spoolwarden.enterprise import store

    copy = pg_db + "_copy"                             # the other copy of the database
    folder = tempfile.mkdtemp(prefix="sw-pooler-", dir="/tmp")    # short: a socket's path has a small limit
    pooler = _Pooler(pg_cluster, folder)
    store.reset_for_tests()
    admin = psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True)
    try:
        admin.execute("SELECT pg_catalog.pg_terminate_backend(pid, 5000) FROM pg_catalog.pg_stat_activity "
                      "WHERE datname = %s", (pg_db,))
        admin.execute(f'CREATE DATABASE "{copy}" TEMPLATE "{pg_db}" OWNER sw_owner')
        etc = os.environ["SPOOLWARDEN_ETC"]
        sw_pg.write_database_xml(Path(etc), replace(pg_cluster, socket_dir=Path(folder)), pg_db)
        yield pooler, store.get("service"), copy
    finally:
        store.reset_for_tests()
        pooler.close()
        admin.execute(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')
        admin.close()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("kind", ["read", "write"])
def test_a_connection_moved_to_a_copy_is_refused_at_its_next_checkout(moved_to_a_copy, pg_db, kind, request):
    pooler, service, copy = moved_to_a_copy
    handle = getattr(service, kind)
    open_tx = handle.plain if kind == "read" else functools.partial(handle.task, "maintenance")
    _one_connection(handle, request)
    with open_tx() as tx:
        conn = tx.cur.connection
        assert tx.cur.execute("SELECT pg_catalog.current_database()").fetchone()[0] == pg_db
    pooler.database = copy
    with pytest.raises(dm.DatastoreRefused) as refused, open_tx():
        pass
    assert refused.value.reason == "identity_mismatch"
    assert not conn.closed    # refused on the client connection that was open before the move


def test_without_a_write_role_a_known_device_reads_and_may_not_write(hub, pg_cluster, pg_db):
    import psycopg

    client, token, _stores = hub
    pairing.hub_id()    # made once, by a write: before the write role goes
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as admin:
        admin.execute("ALTER ROLE sw_service_w NOLOGIN")     # the cluster's: given back below
        try:
            admin.execute("SELECT pg_catalog.pg_terminate_backend(pid, 5000) FROM pg_catalog.pg_stat_activity "
                          "WHERE usename = 'sw_service_w' AND datname = %s", (pg_db,))
            assert _get(client, token, "/api/info").status_code == 200
            answer = client.post("/api/spools/1/link", json={}, headers={"Authorization": f"Bearer {token}"})
            assert answer.status_code == 503, answer.text
        finally:
            admin.execute("ALTER ROLE sw_service_w LOGIN")


def test_inside_an_open_write_the_device_readers_see_it_and_take_no_other_connection(hub, counted):
    _client, token, _stores = hub
    device = pairing.check(token)
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE devices.paired_device SET name = 'renamed', role = 'web'")    # not committed
        _clear(counted)
        assert [d["name"] for d in pairing.devices()] == ["renamed"]
        assert pairing.role_of(device) == "web"
        with pairing.one_request():
            assert pairing.authorize(token) == (device, "web")
        assert counted["checkouts"] == []


def test_a_shared_read_the_server_cut_while_idle_is_replaced(hub):
    pid = "SELECT pg_catalog.pg_backend_pid()"  # which server process answers
    with moved_store.shared():
        with moved_store.read() as tx:
            tx.cur.execute("SELECT pg_catalog.set_config('idle_in_transaction_session_timeout', '200ms', true)")
            one = tx.cur.execute(pid).fetchone()[0]
        time.sleep(1)
        with moved_store.read() as tx:
            assert tx.cur.execute(pid).fetchone()[0] != one


def test_the_web_unit_asking_the_hub_id_is_told_unreachable(hub, monkeypatch):
    monkeypatch.setattr(moved_store, "_NAMED", "web")    # this process now names itself the web unit
    with pytest.raises(Unreachable):
        pairing.hub_id()


def test_the_alert_settings_lock_is_never_taken_with_a_connection_held(hub, monkeypatch):
    client, token, _stores = hub
    real, held_at_take, depth = alerts._lock, [], threading.local()  # the lock; per outermost take: a connection held?

    class Seen:
        def __enter__(self):
            real.acquire()
            depth.n = getattr(depth, "n", 0) + 1
            if depth.n == 1:
                shared = moved_store._SHARED.get()
                held_at_take.append(shared is not None and shared.cm is not None)

        def __exit__(self, *exc):
            depth.n -= 1
            real.release()

    monkeypatch.setattr(alerts, "_lock", Seen())
    assert "hub.storage" in {row["key"] for row in _get(client, token, "/api/health").json()["checks"]}
    assert held_at_take and not any(held_at_take), held_at_take
