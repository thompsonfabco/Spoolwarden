"""T03-5: the native service and apply on PostgreSQL: the store chosen by mode (AT03-7), no file of the inventory opened
with the database away (AT03-6), the maintenance window (AT03-11) with a holder that dies and one renewed past its
lease, an update that brings a new kit field, and requests kept before a restore (D457, AT03-12)."""
from __future__ import annotations

import _thread
from concurrent.futures import ThreadPoolExecutor
import contextlib
import dataclasses
import logging
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401  (fixtures)
from spoolwarden import datastore_mode, inventory_identity, inventory_meta, moved_store, update_preflight
from spoolwarden import native_inventory_service as nis
from spoolwarden.apply.plan import Action, bound_actions
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider, window
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory
from fakes import hub_settings
from test_w01_t03_4 import pg  # noqa: F401  (fixture)


class Away:
    """A PostgreSQL store whose database does not answer."""

    backend = "postgresql"                  # as the real provider
    unavailable = (StoreUnavailable,)       # as the real provider
    rejected = ()                           # nothing reaches a constraint

    def open(self):
        raise StoreUnavailable("no database", reason="test")

    open_reads = open_read_only = open    # the other openers answer the same

    def open_meta(self, *, write):
        return self.open()

    def meta_exists(self):
        return True


@pytest.fixture
def no_files(monkeypatch):
    """Fail on any SQLite open."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"a file of the inventory was opened: {args}")
    monkeypatch.setattr(sqlite3, "connect", refuse)


@pytest.mark.parametrize("method,path", [("GET", "spool"), ("GET", "info"), ("GET", "field/spool"),
                                         ("GET", "setting/currency"), ("POST", "vendor"), ("PUT", "spool/1/use")])
def test_a_database_that_is_away_answers_503_with_a_reason(moved_pg, no_files, tmp_path, inventory_api, method, path):  # noqa: F811
    app = nis.create_app(tmp_path / "inventory.db", provider=Away())
    with TestClient(app, base_url="http://localhost") as client:
        answer = client.request(method, inventory_api + path, json=None if method == "GET" else {"name": "a"})
        ready = client.get("/ready")
    assert answer.status_code == 503 and answer.json()["reason"], answer.text
    assert (ready.status_code, ready.json()["reason"]) == (503, "inventory_unavailable")
    assert list(tmp_path.glob("*.db*")) == []


class Seeded(Away):
    """A PostgreSQL store with no fields yet that keeps what startup opens and adds."""

    def __init__(self):
        self.opens: list[bool] = []                  # the `write` of each metadata open
        self.added: list[tuple[str, str]] = []       # (entity, key) of each field added

    @contextlib.contextmanager
    def open_meta(self, *, write):
        self.opens.append(write)
        yield self

    def transaction(self):
        return contextlib.nullcontext()

    def add_field(self, entity, key, definition):
        self.added.append((entity, key))


@pytest.fixture
def mode_now(monkeypatch):
    """The database mode the service reads, as a one-item list the test may change."""
    now = [datastore_mode.ENTERPRISE_PG]    # the mode of the next read
    monkeypatch.setattr(datastore_mode, "windows", lambda: False)
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(now[0]))
    monkeypatch.setattr(inventory_meta, "list_fields", lambda db, entity: [])
    return now


@pytest.mark.parametrize("mode", [datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED, datastore_mode.HOME])
def test_startup_writes_no_metadata_in_a_refusing_mode(mode_now, tmp_path, inventory_api, mode):
    mode_now[0] = mode    # HOME refuses a PostgreSQL store
    store = Seeded()
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=store), base_url="http://localhost") as client:
        answer = client.get(inventory_api + "field/spool")
    assert (answer.status_code, answer.json()["mode"]) == (503, mode), answer.text
    assert (store.opens, store.added) == ([], [])


def test_startup_seeds_the_fields_in_the_database_mode(mode_now, tmp_path):
    store = Seeded()
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=store), base_url="http://localhost"):
        pass
    assert store.opens == [True]
    assert store.added == [(entity, key) for entity, key, _ in inventory_meta.KIT_FIELDS]


def test_the_fields_are_seeded_once_the_mode_allows_writes_again(mode_now, monkeypatch, tmp_path):
    mode_now[0] = datastore_mode.MIGRATING
    monkeypatch.setattr(nis, "FIELDS_AGAIN", 0.01)
    store = Seeded()
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=store), base_url="http://localhost"):
        time.sleep(0.1)    # several retries, all refused
        assert store.opens == []
        mode_now[0] = datastore_mode.ENTERPRISE_PG
        end = time.monotonic() + 10    # deadline for the retry
        while not store.added and time.monotonic() < end:
            time.sleep(0.01)
    assert store.opens == [True]
    assert store.added == [(entity, key) for entity, key, _ in inventory_meta.KIT_FIELDS]


def test_the_service_serves_postgresql_in_the_database_mode(moved_pg, no_files, tmp_path, inventory_api):  # noqa: F811
    assert nis._backend() is PostgresStoreProvider
    provider = PostgresStoreProvider()
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with TestClient(app, base_url="http://localhost") as client:
            assert client.get("/ready").json() == {"ready": True}
            assert client.get(inventory_api + "info").json()["db_type"] == "postgresql"
            keys = {f["key"] for f in client.get(inventory_api + "field/spool").json()}
            assert client.post(inventory_api + "vendor", json={"name": "a"}).status_code == 200
    finally:
        provider.close()
    assert "nfc_id" in keys and list(tmp_path.iterdir()) == []


def test_the_file_modes_keep_the_file_store(tmp_path):
    assert nis._backend() is None
    paths = {route.path for route in nis.create_app(tmp_path / "inventory.db").routes}
    assert "/ready" not in paths


def _state(pg_role_conn):
    return pg_role_conn("postgres", autocommit=True).execute("SELECT state, token FROM inventory.write_gate").fetchone()


def test_a_window_holds_writers_until_it_is_released(moved_pg, pg, pg_role_conn):  # noqa: F811
    with window.maintenance("update") as check:
        check()
        with pytest.raises(window.Busy):
            with window.maintenance("second"):
                pass
        with pg.open() as repo, pytest.raises(InventoryError) as refused:
            NativeInventory(repo).create_vendor({"name": "a"})
        assert refused.value.status == 503 and _state(pg_role_conn)[0] == "maintenance"
    assert _state(pg_role_conn) == ("idle", None)
    with pg.open() as repo:
        assert NativeInventory(repo).create_vendor({"name": "a"})["id"] == 1


def test_a_window_that_ran_out_is_not_revived_and_its_release_leaves_the_next(moved_pg, pg_role_conn):  # noqa: F811
    owner = pg_role_conn("postgres", autocommit=True)
    with pytest.raises(window.Lost):
        with window.maintenance("update"):
            owner.execute("UPDATE inventory.write_gate SET expires = clock_timestamp() - interval '1 second'")
    with moved_store.write("helper") as tx:
        first = window.acquire(tx.cur, "first")
    owner.execute("UPDATE inventory.write_gate SET expires = clock_timestamp() - interval '1 second'")
    with moved_store.write("helper") as tx:
        second = window.acquire(tx.cur, "second")
    with moved_store.write("helper") as tx:
        window.release(tx.cur, first)
    assert _state(pg_role_conn) == ("maintenance", second)


def test_a_request_kept_for_another_inventory_is_counted_and_never_sent(moved_pg, monkeypatch):  # noqa: F811
    sent = []       # the requests the service was given

    class Service:
        def keyed(self, method, path, body, headers):
            sent.append(headers["Idempotency-Key"])
            raise InventoryError("no answer", status=None)

    monkeypatch.setattr(outbox, "_service", Service)
    monkeypatch.setattr(outbox.moved_store, "in_database", lambda code: True)
    before, after = "a" * 64, "b" * 64
    with pytest.raises(InventoryError):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id=before)
    monkeypatch.setattr("spoolwarden.inventory_identity.authority_id", lambda cfg: after)
    outbox.at_start({"inventory_backend": "native"})
    assert outbox.not_sent_count() == 1 and sent == ["K1"]
    assert outbox.resend_pending(before) == 0 and sent == ["K1"]
    outbox.mark_seen()
    assert outbox.not_sent_count() == 0


def test_the_printer_listener_serves_postgresql_in_the_database_mode(moved_pg, tmp_path, monkeypatch):  # noqa: F811
    import json
    import sys

    import uvicorn

    started = []        # the applications main() started
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.append(app))
    given = []          # the stores they were given
    create = nis.create_app
    monkeypatch.setattr(nis, "create_app", lambda *args, **kwargs: given.append(kwargs.get("provider"))
                        or create(*args, **kwargs))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "127.0.0.1", "clients": ["127.0.0.1"], "armed": True}), encoding="utf-8")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(sys, "argv", ["native-inventory", str(tmp_path / "inventory.db"), "--legacy-policy", str(policy)])
    nis.main()
    assert len(started) == 1 and getattr(given[0], "backend", "") == "postgresql"


def test_fields_that_could_not_be_added_are_added_later(moved_pg, tmp_path, monkeypatch, inventory_api):  # noqa: F811
    tried = []          # the attempts made
    seed = nis._seed_fields
    monkeypatch.setattr(nis, "FIELDS_AGAIN", 0.05)
    monkeypatch.setattr(nis, "_seed_fields", lambda store, log: bool(tried.append(1)) if not tried else seed(store, log))
    provider = PostgresStoreProvider()
    try:
        with TestClient(nis.create_app(tmp_path / "inventory.db", provider=provider), base_url="http://localhost") as client:
            for _ in range(100):
                keys = {field["key"] for field in client.get(inventory_api + "field/spool").json()}
                if "nfc_id" in keys:
                    break
                time.sleep(0.05)
    finally:
        provider.close()
    assert "nfc_id" in keys


def test_an_updates_window_is_checked_before_the_install_and_only_warns_after_it(moved_pg, pg_role_conn, capsys):  # noqa: F811
    owner = pg_role_conn("postgres", autocommit=True)
    lapse = "UPDATE inventory.write_gate SET expires = clock_timestamp() - interval '1 second'"   # the window runs out
    with update_preflight._window() as check:
        check()
        owner.execute(lapse)
        with pytest.raises(window.Lost):
            check()
    with update_preflight._window():
        owner.execute(lapse)
    assert "maintenance window ended early" in capsys.readouterr().err


# --------------------------------------------------------------------------------- the window's holder, renewal, fields

def _gate_locks(owner) -> int:
    """Locks on the gate row's table that a writer or a holder takes (a plain read's lock is not one)."""
    return owner.execute("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                         " WHERE c.relname = 'write_gate' AND l.mode <> 'AccessShareLock'").fetchone()[0]


def _vendor(pg, name):  # noqa: F811
    with pg.open() as repo:
        return NativeInventory(repo).create_vendor({"name": name})


def test_a_holder_that_dies_while_writes_wait_leaves_nothing_locked(moved_pg, pg, pg_role_conn,  # noqa: F811
                                                                    monkeypatch):
    """A holder that dies while taking the window frees the waiting writer at once; one that dies holding a window
    (no renewal, no release) holds writers off only until its lease ends. Nothing stays locked after either."""
    owner = pg_role_conn("postgres", autocommit=True)
    holder = pg_role_conn("helper_w")       # the holder's own session, as root's update has it
    pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    window.acquire(holder.cursor(), "update@dying")     # the gate row is locked, the window not committed yet
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(_vendor, pg, "waited")
        for _ in range(100):        # until the writer waits for the gate row
            if owner.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                             " AND wait_event_type = 'Lock'").fetchone()[0]:
                break
            time.sleep(0.02)
        assert not waiting.done()
        owner.execute("SELECT pg_terminate_backend(%s)", (pid,))
        assert waiting.result(timeout=10)["name"] == "waited"
    assert _state(pg_role_conn) == ("idle", None) and _gate_locks(owner) == 0

    monkeypatch.setattr(window, "LEASE", "1 second")
    with moved_store.write("helper") as tx:         # taken; then its holder dies: no renewal, no release
        window.acquire(tx.cur, "update@gone")
    started = time.monotonic()          # when the holder died
    with pytest.raises(InventoryError) as refused:
        _vendor(pg, "early")
    assert refused.value.status == 503
    for _ in range(100):        # the writes wait for the lease to end, then go on
        try:
            _vendor(pg, "after")
            break
        except InventoryError as exc:
            assert exc.status == 503
            time.sleep(0.05)
    assert time.monotonic() - started < 3.0 and _gate_locks(owner) == 0
    with window.maintenance("next") as check:       # the next holder gets it at once
        check()
    assert _state(pg_role_conn) == ("idle", None)


def test_a_window_renewed_past_its_lease_stays_held(moved_pg, pg, pg_role_conn, monkeypatch):  # noqa: F811
    """60 s and 20 s shortened to 1 s and 0.25 s; the real renewal thread keeps the window over three leases."""
    monkeypatch.setattr(window, "LEASE", "1 second")
    monkeypatch.setattr(window, "RENEW", 0.25)
    owner = pg_role_conn("postgres", autocommit=True)
    with window.maintenance("update") as check:
        token = _state(pg_role_conn)[1]     # the holder's
        first = owner.execute("SELECT expires FROM inventory.write_gate").fetchone()[0]     # the end it was taken with
        time.sleep(3.0)
        assert _state(pg_role_conn) == ("maintenance", token)
        assert owner.execute("SELECT expires > %s + interval '1 second' FROM inventory.write_gate",
                             (first,)).fetchone()[0] is True
        with pytest.raises(InventoryError) as refused:
            _vendor(pg, "a")
        assert refused.value.status == 503
        check()
    assert _state(pg_role_conn) == ("idle", None)
    assert _vendor(pg, "a")["id"] == 1


def test_an_update_with_a_new_kit_field_gets_it_after_the_window(moved_pg, tmp_path, monkeypatch,  # noqa: F811
                                                                  inventory_api):
    """Apply leaves `ensure_fields` out in the database mode; the service, restarted inside the update's window, cannot
    add the fields there, starts anyway, and adds the new release's field once the window ends."""
    new = ("spool", "dried_at", "datetime")     # the field the new release brings
    monkeypatch.setattr(inventory_meta, "KIT_FIELDS", (*inventory_meta.KIT_FIELDS, new))
    monkeypatch.setattr(nis, "FIELDS_AGAIN", 0.05)
    planned = [Action("ensure_fields"), Action("daemon_reload")]   # the update's plan, in part
    assert bound_actions(planned) == [Action("daemon_reload")]

    def keys(client):
        return {field["key"] for field in client.get(inventory_api + "field/spool").json()}

    provider = PostgresStoreProvider()
    try:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with contextlib.ExitStack() as running:
            with window.maintenance("update"):
                client = running.enter_context(TestClient(app, base_url="http://localhost"))   # the restarted service
                assert "dried_at" not in keys(client)      # it started, without the fields
            for _ in range(100):
                if "dried_at" in keys(client):
                    break
                time.sleep(0.05)
            assert {"dried_at", "nfc_id"} <= keys(client)
    finally:
        provider.close()


# --------------------------------------------------------------------------------- a restore with kept requests

def test_requests_kept_before_a_restore_are_set_aside_counted_and_never_sent(moved_pg, pg_role_conn,  # noqa: F811
                                                                            monkeypatch):
    """D457 with the database's own identity: the restore raises the selection's generation (as `backup_io` does), and
    the Hub's start sets the kept requests aside; no later send, catch-up or start sends them."""
    sent = []       # the keys the service was given

    class Service:
        def keyed(self, method, path, body, headers):
            sent.append(headers["Idempotency-Key"])
            raise InventoryError("no answer", status=None, unsure=True)

    monkeypatch.setattr(outbox, "_service", Service)
    cfg = dict(hub_settings.NATIVE)      # the Hub's inventory selection: the built-in inventory
    before = inventory_identity.authority_id(cfg)
    for spool in (1, 2):        # two spools: neither request waits behind the other
        with pytest.raises(InventoryError):
            outbox.send(f"use:P1:e{spool}", "PUT", f"spool/{spool}/use", {"use_weight": 3}, dataset_id=before)
    inventory_identity.rotate(cfg)          # the restore
    after = inventory_identity.authority_id(cfg)
    assert after != before

    def no_retry(seconds):
        raise AssertionError("the start's look failed")

    outbox.at_start(cfg, pause=no_retry)
    assert outbox.not_sent_count() == 2
    assert outbox.resend_pending(after) == 0 and outbox.resend_pending(before) == 0
    for dataset in (after, before):
        with pytest.raises(InventoryError) as aside:
            outbox.resend_kept("use:P1:e1", dataset_id=dataset)
        assert aside.value.body["code"] == "outbox_other_dataset"
    with pytest.raises(InventoryError) as again:
        outbox.send("use:P1:e1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id=after)
    assert again.value.body["code"] == "outbox_other_dataset"
    assert sent == ["use:P1:e1", "use:P1:e2"]
    outbox.mark_seen()
    assert outbox.not_sent_count() == 0
    assert pg_role_conn("postgres", autocommit=True).execute(       # kept as evidence
        "SELECT count(*) FROM ops.inventory_outbox WHERE not_sent_at IS NOT NULL").fetchone()[0] == 2


def _write_mode(original, mode):
    """Write the host's real mode record: `original` moved to `mode`; None puts `original` back."""
    record = original if mode is None else dataclasses.replace(
        original, mode=mode, earlier_mode=datastore_mode.ENTERPRISE_PG if mode == datastore_mode.MIGRATING else "",
        reason="migration_interrupted" if mode == datastore_mode.RECOVERY_REQUIRED else "")
    with datastore_mode.record_lock():
        datastore_mode.write_record(record)


def _run_service(monkeypatch, tmp_path, drive):
    """One run of main() under a real uvicorn, `drive(client)` beside it: the exit code, None for a plain stop."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(nis, "MOVED_CHECK", 0.05)
    monkeypatch.setattr(sys, "argv", ["native-inventory", str(tmp_path / "inventory.db"), "--port", str(port)])
    over = threading.Event()    # main() has returned
    failures = []               # what `drive` raised

    def beside():
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"host": "localhost"}, timeout=20) as client:
                end = time.monotonic() + 20    # deadline for the listener
                while True:
                    try:
                        client.get("/ready")
                        break
                    except httpx.TransportError:
                        assert time.monotonic() < end, "the service did not start"
                        time.sleep(0.02)
                stops = drive(client)
            if stops or not over.wait(20):
                _thread.interrupt_main(signal.SIGINT)
        except BaseException as exc:    # handed to the test's thread
            failures.append(exc)
            if not over.is_set():
                _thread.interrupt_main(signal.SIGINT)

    helper = threading.Thread(target=beside, daemon=True)
    helper.start()
    code = None    # the exit code of main()
    try:
        nis.main()
    except SystemExit as exc:
        code = exc.code
    finally:
        over.set()
        helper.join(30)
    if failures:
        raise failures[0]
    return code


def _keys(client, inventory_api):
    answer = client.get(inventory_api + "/field/spool")
    assert answer.status_code == 200, answer.text
    return {field["key"] for field in answer.json()}


_SPOOL_KEYS = {key for entity, key, _ in inventory_meta.KIT_FIELDS if entity == "spool"}    # the Hub's own, on a spool


@pytest.mark.parametrize("mode", [datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED])
def test_a_service_started_in_a_refusing_mode_starts_again_on_postgresql(moved_pg, monkeypatch, tmp_path,  # noqa: F811
                                                                        inventory_api, mode):
    original = datastore_mode.read_mode().record
    _write_mode(original, mode)

    def refused_then_allowed(client):
        time.sleep(0.5)    # several looks at the mode: it stays up and writes nothing
        answer = client.get(inventory_api + "/field/spool")
        assert (answer.status_code, answer.json()["mode"]) == (503, mode), answer.text
        assert list(tmp_path.glob("*.db*")) == []
        _write_mode(original, None)

    assert _run_service(monkeypatch, tmp_path, refused_then_allowed) == 1

    def seeded(client):
        assert _SPOOL_KEYS <= _keys(client, inventory_api)
        return True

    assert _run_service(monkeypatch, tmp_path, seeded) is None    # what systemd starts next
    assert list(tmp_path.glob("*.db*")) == []


def test_a_request_in_flight_finishes_on_its_store_before_the_service_ends(moved_pg, monkeypatch, tmp_path,  # noqa: F811
                                                                          inventory_api):
    original = datastore_mode.read_mode().record
    hold, entered, release = threading.Event(), threading.Event(), threading.Event()
    listed = inventory_meta.list_fields

    def slow(db, entity):
        if hold.is_set():
            entered.set()
            assert release.wait(20)
        return listed(db, entity)

    monkeypatch.setattr(inventory_meta, "list_fields", slow)

    def switched_under_a_request(client):
        hold.set()
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(_keys, client, inventory_api)
            assert entered.wait(20)
            _write_mode(original, datastore_mode.HOME)    # names the file store
            time.sleep(0.5)
            assert not request.done()
            release.set()
            assert _SPOOL_KEYS <= request.result(20)

    assert _run_service(monkeypatch, tmp_path, switched_under_a_request) == 1
    assert list(tmp_path.glob("*.db*")) == []


def test_the_refusal_log_names_the_mode_and_the_reason(moved_pg, caplog):  # noqa: F811
    _write_mode(datastore_mode.read_mode().record, datastore_mode.MIGRATING)
    log = logging.getLogger("test_refusal_log")    # a logger of the test's own
    assert nis._seed_fields(PostgresStoreProvider(), log) is False
    assert "DatastoreRefused: mode MIGRATING, reason migrating" in caplog.text
