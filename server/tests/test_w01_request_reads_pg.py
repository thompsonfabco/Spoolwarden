"""In ENTERPRISE_PG a request asks each thing once: the connection checkouts of a request are pinned, a device request
that only reads takes no table lock, and a changed database is still refused."""
from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import datastore_mode as dm
from spoolwarden import moved_store, pairing

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the host record and the certificate are Linux's")  # Linux only

LOCK = "LOCK TABLE devices.paired_device IN SHARE ROW EXCLUSIVE MODE"  # what a pairing writer holds
# checkouts one request may take, with room for one more than measured when the pin was set
MOST = {"/api/info": 4, "/api/alerts": 6}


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
        assert not [s for s in counted["statements"] if "current_database" in s], path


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
            reads = threads.submit(lambda: (pairing.check(token), [d["id"] for d in pairing.devices()],
                                            pairing.role_of(device), pairing.station_info()))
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


def test_a_database_that_changed_is_still_refused_on_a_kept_connection(hub, pg_cluster, pg_db, monkeypatch):
    import psycopg

    from spoolwarden.enterprise.store import datastore_identity

    _client, _token, stores = hub
    asked, ask = [], datastore_identity._server_identity  # the connections that asked the server who it is

    def server_identity(cursor):
        asked.append(cursor.connection)
        return ask(cursor)

    monkeypatch.setattr(datastore_identity, "_server_identity", server_identity)
    handle = stores["service"].read
    handle._connector._pool.resize(1, 1)
    with handle.plain() as tx:
        conn = tx.cur.connection
    assert conn.sw_identity[0] == pg_db

    conn.sw_identity = ("another", "1")          # what the connection kept is wrong: asked again before a refusal
    with handle.plain() as tx:
        assert tx.cur.connection is conn
    assert conn.sw_identity[0] == pg_db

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
        # a swap ends the connections; the new one asks the database and cluster itself
        admin.execute("SELECT pg_catalog.pg_terminate_backend(%s)", (conn.info.backend_pid,))
    with handle.plain() as tx:
        new = tx.cur.connection
    assert new is not conn and new in asked     # at its configure or at this checkout, whichever opened it
