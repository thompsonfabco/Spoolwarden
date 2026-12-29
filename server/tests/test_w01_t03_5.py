"""T03-5: the native service and apply on PostgreSQL: the store chosen by mode (AT03-7), no file of the inventory opened
with the database away (AT03-6), the maintenance window (AT03-11) with a holder that dies and one renewed past its
lease, an update that brings a new kit field, and requests kept before a restore (D457, AT03-12)."""
from __future__ import annotations

import _thread
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
import dataclasses
import json
import logging
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from unittest import mock

import httpx
import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401  (fixtures)
from spoolwarden import datastore_mode, http_body, inventory_identity, inventory_meta, moved_store, pairing, update_preflight
from spoolwarden import native_inventory_service as nis
from spoolwarden.apply.plan import Action, bound_actions
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider, window
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory, create_empty
from fakes import hub_settings
from test_w01_t03_4 import pg  # noqa: F401  (fixture)


WINDOWS = datastore_mode.windows()    # the Windows Hub: no mode record, so no database store and no refusing mode
never_refusing = pytest.mark.skipif(WINDOWS, reason="the Windows Hub has no mode record: its mode never refuses")    # for those cases only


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


posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.O_NOFOLLOW: the Linux record reader of datastore_mode")    # HOME is read as a Linux Hub reads it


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


@pytest.mark.parametrize("mode", [datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED,
                                  pytest.param(datastore_mode.HOME, marks=posix_only)])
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


@pytest.fixture
def as_hub():
    """The test's writes use the Hub's role, also when the tests run as root."""
    before = moved_store._NAMED  # the process name to go back to
    moved_store.name_process("service")
    try:
        yield
    finally:
        moved_store.name_process(before)


def test_a_request_kept_for_another_inventory_is_counted_and_never_sent(moved_pg, monkeypatch, as_hub):  # noqa: F811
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
    """60 s and 20 s shortened to 4 s and 0.25 s (less lets a loaded box miss a renewal); the real renewal thread keeps
    the window over three leases."""
    monkeypatch.setattr(window, "LEASE", "4 seconds")
    monkeypatch.setattr(window, "RENEW", 0.25)
    owner = pg_role_conn("postgres", autocommit=True)
    with window.maintenance("update") as check:
        token = _state(pg_role_conn)[1]     # the holder's
        first = owner.execute("SELECT expires FROM inventory.write_gate").fetchone()[0]     # the end it was taken with
        time.sleep(12.0)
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

@pytest.mark.skipif(datastore_mode.windows(), reason="the Windows Hub has no mode record, so no database-backed Hub")
def test_requests_kept_before_a_restore_are_set_aside_counted_and_never_sent(moved_pg, pg_role_conn,  # noqa: F811
                                                                            monkeypatch, as_hub):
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


def _change_mode(tmp_path, original, mode):
    """The mode comes to name the other store than the one the service started on: the host's record is written, or
    on Windows the flag the stand-in look reads."""
    if not WINDOWS:
        _write_mode(original, mode)
        return
    (tmp_path / "flags").mkdir(exist_ok=True)
    (tmp_path / "flags" / "moved").write_bytes(b"moved")


def _run_service(monkeypatch, tmp_path, drive):
    """One run of main() under a real uvicorn, `drive(client)` beside it: the exit code, None for a plain stop."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(nis, "MOVED_CHECK", 0.05)
    monkeypatch.setattr(nis, "_end_hard", lambda due, told: None)    # this process is pytest's: it is never ended
    monkeypatch.setattr(sys, "argv", ["native-inventory", str(tmp_path / "inventory.db"), "--port", str(port)])
    over = threading.Event()    # main() has returned
    failures = []               # what `drive` raised
    made = []                   # the database providers main() built: their pools are closed here, as a process end does
    create = nis.create_app

    def created(*args, **options):
        made.append(options.get("provider"))
        return create(*args, **options)

    monkeypatch.setattr(nis, "create_app", created)

    def stop():    # asked again until main() has returned: one that comes before uvicorn's handler is lost
        while not over.is_set():
            _thread.interrupt_main(signal.SIGINT)
            over.wait(5)    # slowly: a second SIGINT ends a server without its orderly stop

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
                stop()
        except BaseException as exc:    # handed to the test's thread
            failures.append(exc)
            stop()

    helper = threading.Thread(target=beside, daemon=True)
    helper.start()
    code = None    # the exit code of main()
    try:
        nis.main()
    except SystemExit as exc:
        code = exc.code
    except KeyboardInterrupt:
        if not failures:    # the helper's own failure says more than its stop
            raise
    finally:
        over.set()
        helper.join(30)
        for provider in made:    # left to the collector, an open pool takes 15 s to go inside a later test
            if provider is not None and hasattr(provider, "close"):
                provider.close()
    if failures:
        raise failures[0]
    return code


def _keys(client, inventory_api):
    answer = client.get(inventory_api + "/field/spool")
    assert answer.status_code == 200, answer.text
    return {field["key"] for field in answer.json()}


_SPOOL_KEYS = {key for entity, key, _ in inventory_meta.KIT_FIELDS if entity == "spool"}    # the Hub's own, on a spool


@never_refusing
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
    if WINDOWS:    # the service in this process: on its files, and the stand-in for the look
        _on_the_file_store(original, tmp_path)
        monkeypatch.setattr(nis, "_store_moved", lambda in_database: (tmp_path / "flags" / "moved").exists())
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
            _change_mode(tmp_path, original, datastore_mode.HOME)    # names the other store
            time.sleep(0.5)
            assert not request.done()
            release.set()
            assert _SPOOL_KEYS <= request.result(20)

    assert _run_service(monkeypatch, tmp_path, switched_under_a_request) == 1
    assert WINDOWS or list(tmp_path.glob("*.db*")) == []    # on the database no file of the inventory is made


@never_refusing
def test_the_refusal_log_names_the_mode_and_the_reason(moved_pg, caplog):  # noqa: F811
    _write_mode(datastore_mode.read_mode().record, datastore_mode.MIGRATING)
    log = logging.getLogger("test_refusal_log")    # a logger of the test's own
    assert nis._seed_fields(PostgresStoreProvider(), log) is False
    assert "DatastoreRefused: mode MIGRATING, reason migrating" in caplog.text


# --------------------------------------------------------------------------------- the stop, in a service process

_SERVER = Path(__file__).resolve().parent.parent    # the folder the child imports the product from

# The service as systemd runs it, in a process of its own: main() under uvicorn, its signals its own. Only the period of
# the look is shortened; `hooks` is what a test adds before main().
_CHILD = """
import asyncio, signal, sys, time
from pathlib import Path
from spoolwarden import native_inventory_service as nis
nis.MOVED_CHECK = 0.05
signal.signal(signal.SIGINT, signal.default_int_handler)    # as systemd starts it: not ignored
flags = Path(sys.argv.pop(1))
exec(sys.argv.pop(1))
nis.main()
"""

_HELD_WRITE = (    # hook: a vendor is not written until the test makes `release`
"""
from spoolwarden.inventory_database import NativeInventory
made = NativeInventory.create_vendor
def held(self, body):
    (flags / "entered").touch()
    while not (flags / "release").exists():
        time.sleep(0.02)
    return made(self, body)
NativeInventory.create_vendor = held
""")

_NEVER_ANSWERED = (    # hook: a write is made and its answer never comes
"""
pooled = nis.run_in_threadpool
async def stuck(function, *args):
    result = await pooled(function, *args)
    if function.__name__ == "dispatch_admitted":
        (flags / "entered").touch()
        await asyncio.sleep(3600)
    return result
nis.run_in_threadpool = stuck
""")

_LOOK_FAILS_ONCE = (    # hook: the first look at the mode raises
"""
look = nis._store_moved
def once(in_database):
    if not (flags / "raised").exists():
        (flags / "raised").touch()
        raise RuntimeError("can't start new thread")
    return look(in_database)
nis._store_moved = once
""")


# A Windows Hub's mode is fixed in code, and it has no database store. The service's end is the same code there, so on
# Windows a test starts it on its two files, and a file of the test's own says that the mode names the other store.
_STAND_IN = """
import os
from spoolwarden import datastore_mode
datastore_mode._flag_there = os.path.exists     # only asks: the record's reader refuses a file just written on ReFS
def stand_in(in_database):
    return datastore_mode._flag_there(flags / "moved")    # looked up each time, so that a test can make it hang
nis._store_moved = stand_in
"""
# the exit code of a stop that was asked for and went through: what ends the process is the signal asked with
STOPPED = 3 if WINDOWS else -signal.SIGTERM


def _ask_to_stop(process) -> None:
    """Ask the service to stop, as the system it runs on does: SIGTERM, or Ctrl+Break on Windows."""
    process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _until(what, told: str, seconds: float = 20):
    end = time.monotonic() + seconds    # deadline of the wait
    while not what():
        assert time.monotonic() < end, told
        time.sleep(0.02)


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


@contextlib.contextmanager
def _service(tmp_path, *arguments, hooks: str = "", port: int | None = None, listens: bool = True):
    """A service process listening on `port`: (the process, the port, the folder of its flags, its log). `listens`
    False: the port is not waited for."""
    flags, log = tmp_path / "flags", tmp_path / "service.log"
    flags.mkdir(exist_ok=True)
    if WINDOWS:
        (flags / "moved").unlink(missing_ok=True)
        if not (tmp_path / "inventory.db").exists():
            _on_the_file_store(None, tmp_path)
        hooks = _STAND_IN + hooks
    if port is None:
        port = _free_port()
        arguments = (*arguments, "--port", str(port))
    path = os.pathsep.join(str(p) for p in (_SERVER / "tests" / "datastore_harness", _SERVER,
                                            _SERVER.parent / "tools" / "testenv_plugin"))
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(flags), hooks, str(tmp_path / "inventory.db"), *arguments],
            env={**os.environ, "PYTHONPATH": path}, cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0)    # so Ctrl+Break reaches it alone
    try:
        _until(lambda: not listens or process.poll() is not None or _listening(port), "the service did not start", 60)
        assert process.poll() is None, log.read_text(errors="replace")
        yield process, port, flags, log
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(10)


def _client(port: int):
    return httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"host": "localhost"}, timeout=30)


def _vendors(pg, original, tmp_path) -> list[str]:
    """The vendors the service wrote: in the database, read with the mode naming it again, or on Windows in its file."""
    if WINDOWS:
        with contextlib.closing(sqlite3.connect(tmp_path / "inventory.db")) as db:
            return sorted(vendor["name"] for vendor in NativeInventory(db).list_vendors())
    _write_mode(original, None)
    with pg.open() as repo:
        return sorted(vendor["name"] for vendor in NativeInventory(repo).list_vendors())


def test_an_unfinished_request_is_answered_and_the_service_ends(moved_pg, pg, tmp_path,  # noqa: F811
                                                                inventory_api):
    original = datastore_mode.read_mode().record
    with _service(tmp_path) as (process, port, _, log), socket.create_connection(("127.0.0.1", port)) as caller:
        caller.sendall(f"POST {inventory_api}vendor HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                       "Content-Length: 100\r\n\r\n{\"na".encode())
        time.sleep(0.5)
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(15) == 1, log.read_text(errors="replace")
        assert time.monotonic() - started < 10      # far below STOP_LIMIT: the body was ended, not waited for
        caller.settimeout(5)
        answer = caller.recv(65536)
        assert answer.startswith(b"HTTP/1.1 503") and b"send the request again" in answer, answer
    assert _vendors(pg, original, tmp_path) == []


def test_a_long_write_in_flight_finishes_and_is_answered(moved_pg, pg, tmp_path, inventory_api):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_HELD_WRITE) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "long"})
        _until((flags / "entered").exists, "the write did not begin")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        time.sleep(2.0)
        assert not request.done() and process.poll() is None
        (flags / "release").touch()
        assert request.result(20).status_code == 200
        assert process.wait(20) == 1, log.read_text(errors="replace")
    assert "Application shutdown complete" in log.read_text(errors="replace")     # waited for, not forced
    assert _vendors(pg, original, tmp_path) == ["long"]


def test_a_write_over_the_limit_loses_its_answer_and_is_still_whole(moved_pg, pg, tmp_path,  # noqa: F811
                                                                    inventory_api):
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_HELD_WRITE + "nis.STOP_LIMIT = 1") as (process, port, flags, log), \
            _client(port) as client, ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "slow"})
        _until((flags / "entered").exists, "the write did not begin")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        time.sleep(2.5)     # past the limit
        (flags / "release").touch()
        assert request.result(20).status_code == 500
        assert process.wait(20) == 1, log.read_text(errors="replace")
    assert _vendors(pg, original, tmp_path) == ["slow"]


def test_a_request_never_answered_holds_the_end_no_longer_than_the_limit(moved_pg, pg, tmp_path,  # noqa: F811
                                                                         inventory_api):
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_NEVER_ANSWERED + "nis.STOP_LIMIT = 1") as (process, port, flags, log), \
            _client(port) as client, ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "made"})
        _until((flags / "entered").exists, "the write did not end")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(15) == 1, log.read_text(errors="replace")
        assert request.result(20).status_code == 500
    assert _vendors(pg, original, tmp_path) == ["made"]


def test_a_look_that_raises_is_logged_and_made_again(moved_pg, tmp_path):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_LOOK_FAILS_ONCE) as (process, _, flags, log):
        _until((flags / "raised").exists, "no look was made")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(20) == 1, log.read_text(errors="replace")
    text = log.read_text(errors="replace")
    assert "it is looked at again" in text and "can't start new thread" in text


_TELLS_ASKED = (    # hook: a flag once the service asks for its own end, which begins the limits of the hard end
"""
arm = nis._arm_end
def armed(asked):
    begin = asked.set
    def seen():
        (flags / "asked").touch()
        begin()
    asked.set = seen
    arm(asked)
nis._arm_end = armed
""")


def test_a_stop_asked_for_is_not_forced_by_a_change_of_mode(moved_pg, pg, tmp_path,  # noqa: F811
                                                            inventory_api):
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_HELD_WRITE + _TELLS_ASKED) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "kept"})
        _until((flags / "entered").exists, "the write did not begin")
        _ask_to_stop(process)     # as `systemctl stop`
        _until(lambda: not _listening(port), "the stop did not begin")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        time.sleep(1.0)     # several looks
        assert not request.done() and process.poll() is None
        assert not (flags / "asked").exists()     # the requested stop stays the only one: no hard end is armed
        (flags / "release").touch()
        assert request.result(20).status_code == 200
        assert process.wait(20) == STOPPED, log.read_text(errors="replace")     # a clean stop to systemd
    assert "Application shutdown complete" in log.read_text(errors="replace")
    assert _vendors(pg, original, tmp_path) == ["kept"]


_SHORT_LIMITS = "nis.STOP_LIMIT = 2\nnis.END_LIMIT = 2\n"    # hook: the two limits, made short

_FROZEN_DISK = (    # hook: a stand-in for a disk that does not answer: the row is written and the commit never comes
"""
from spoolwarden.inventory_database import NativeInventory
saved = NativeInventory._save
def frozen(self, *args, **kwargs):
    saved(self, *args, **kwargs)
    (flags / "entered").touch()
    while True:
        time.sleep(1)
NativeInventory._save = frozen
""")


def _server_processes(data: Path) -> list[int]:
    """The pids of the PostgreSQL server whose data folder is `data`: the postmaster first, then its children."""
    postmaster = int((data / "postmaster.pid").read_text().split()[0])
    found = [postmaster]
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            if int(stat.read_text().rsplit(")", 1)[1].split()[1]) == postmaster:    # its parent
                found.append(int(stat.parent.name))
    return found


def _ended_hard(process, log, started: float) -> str:
    """The service is gone within the two short limits, as a failure and with the line that says so: its log."""
    assert process.wait(20) == 1, log.read_text(errors="replace")
    took = time.monotonic() - started    # seconds from the mode change to the end
    print(f"ended {took:.2f} s after the mode change")
    text = log.read_text(errors="replace")
    assert 3.5 < took < 9 and "it is ended now. Still running:" in text, (took, text)
    return text


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="freezes the server's processes")
def test_a_database_that_does_not_answer_holds_the_end_no_longer_than_both_limits(  # noqa: F811
        moved_pg, pg, tmp_path, inventory_api, pg_cluster, pg_db):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as connection:
        data = Path(connection.execute("SHOW data_directory").fetchone()[0])
    original = datastore_mode.read_mode().record
    frozen: list[int] = []    # the stopped processes, woken again whatever happens
    with _service(tmp_path, hooks=_HELD_WRITE + _SHORT_LIMITS) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "frozen"})
        _until((flags / "entered").exists, "the write did not begin")
        try:
            for pid in _server_processes(data):
                os.kill(pid, signal.SIGSTOP)
                frozen.append(pid)
            (flags / "release").touch()
            time.sleep(0.5)
            started = time.monotonic()    # when the mode changed
            _write_mode(original, datastore_mode.HOME)
            assert "native_inventory_service.py" in _ended_hard(process, log, started)
            assert request.result(20).status_code == 500
        finally:
            for pid in frozen:
                os.kill(pid, signal.SIGCONT)
    _write_mode(original, None)
    with _service(tmp_path, "--port", str(port), port=port), _client(port) as client:    # the port is free again
        assert client.get(inventory_api + "vendor").json() == []
    assert _vendors(pg, original, tmp_path) == []


def test_a_disk_that_does_not_answer_holds_the_end_no_longer_than_both_limits(moved_pg, pg, tmp_path,  # noqa: F811
                                                                              inventory_api):
    original = datastore_mode.read_mode().record
    database = tmp_path / "inventory.db"
    _on_the_file_store(original, tmp_path)    # the service starts on the file store
    with _service(tmp_path, hooks=_FROZEN_DISK + _SHORT_LIMITS) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "half"})
        _until((flags / "entered").exists, "the write did not begin")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, None)
        assert "create_vendor" in _ended_hard(process, log, started)
        assert request.result(20).status_code == 500
    with contextlib.closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    _on_the_file_store(original, tmp_path)
    with _service(tmp_path, "--port", str(port), port=port), _client(port) as client:    # the port is free again
        assert client.get(inventory_api + "vendor").json() == []


def test_a_write_past_the_limit_at_a_requested_stop_is_whole_or_not_at_all(moved_pg, pg, tmp_path,  # noqa: F811
                                                                            inventory_api):
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_HELD_WRITE + _SHORT_LIMITS) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, inventory_api + "vendor", json={"name": "cut"})
        _until((flags / "entered").exists, "the write did not begin")
        started = time.monotonic()    # when the stop was asked for
        _ask_to_stop(process)
        assert process.wait(20) == STOPPED, log.read_text(errors="replace")
        print(f"ended {time.monotonic() - started:.2f} s after the stop was asked for")
        assert request.exception(20) is not None or request.result().status_code >= 500    # no success was told
    assert _vendors(pg, original, tmp_path) in ([], ["cut"])


@pytest.mark.parametrize("path", ["vendor", "setting/currency"])
def test_an_unfinished_request_of_a_listed_client_is_answered_at_the_end(moved_pg, tmp_path,  # noqa: F811
                                                                         inventory_api, path):
    original = datastore_mode.read_mode().record
    port = _free_port()
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "127.0.0.1", "clients": ["127.0.0.1"], "armed": True}), encoding="utf-8")
    hooks = f"""
from spoolwarden import inventory_api_clients as api
listed = api.ClientList("127.0.0.1", (api.Client("127.0.0.1", "tool", api.READ_WRITE),))
nis._listener_clients = lambda path: listed
nis.takeover.PORT = {port}
nis.RUNTIME_FOLDER = Path({str(tmp_path)!r})
from spoolwarden import http_body
read = http_body.read_bytes
async def reading(*args, **kwargs):
    (flags / "reading").touch()
    return await read(*args, **kwargs)
http_body.read_bytes = reading
"""
    with _service(tmp_path, "--legacy-policy", str(policy), hooks=hooks, port=port) as (process, _, flags, log), \
            socket.create_connection(("127.0.0.1", port)) as caller:
        caller.sendall(f"POST {inventory_api}{path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                       "Content-Length: 100\r\n\r\n{\"na".encode())
        _until(lambda: (flags / "reading").exists(), "the service did not start to read the body")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(15) == 1, log.read_text(errors="replace")
        assert time.monotonic() - started < 10      # far below STOP_LIMIT: the body was ended, not waited for
        caller.settimeout(5)
        answer = caller.recv(65536)
        assert answer.startswith(b"HTTP/1.1 503") and b"send the request again" in answer, answer


def test_a_body_that_is_complete_when_the_stop_comes_is_read():
    async def run():
        async def receive():
            return {"type": "http.request", "body": b'{"name": "all"}', "more_body": False}

        stop = asyncio.Event()
        stop.set()
        request = Request({"type": "http", "method": "POST", "headers": []}, receive)
        return await http_body.read_json_object(request, stop=stop)

    assert asyncio.run(run()) == {"name": "all"}


@never_refusing
@pytest.mark.parametrize("mode", [datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED])
def test_a_service_on_postgresql_stays_in_a_refusing_mode(moved_pg, tmp_path, inventory_api, mode):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path) as (process, port, _, log), _client(port) as client:
        _write_mode(original, mode)
        time.sleep(1.0)     # several looks
        assert process.poll() is None, log.read_text(errors="replace")
        answer = client.get(inventory_api + "field/spool")
        assert (answer.status_code, answer.json()["mode"]) == (503, mode), answer.text
        _write_mode(original, None)
        assert client.get(inventory_api + "field/spool").status_code == 200
        assert process.poll() is None


@pytest.mark.parametrize("mode", [datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED])
def test_a_mode_that_starts_to_refuse_during_the_look_names_no_store(monkeypatch, mode):
    answers = [datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG)]     # the first read; every later one refuses
    monkeypatch.setattr(datastore_mode, "read_mode",
                        lambda *_a, **_k: answers.pop() if answers else datastore_mode.ModeState(mode, reason="test"))
    assert not nis._store_moved(True)
    assert not nis._store_moved(True)


@pytest.mark.parametrize("listener", ["local", "legacy", "tls", "nfc"])
def test_each_listener_ends_when_the_mode_names_the_other_store(moved_pg, tmp_path, listener):  # noqa: F811
    original = datastore_mode.read_mode().record
    arguments, hooks, port = [], f"nis.RUNTIME_FOLDER = Path({str(tmp_path)!r})\n", None
    if listener == "legacy":
        port = _free_port()
        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"bind": "127.0.0.1", "clients": ["127.0.0.1"], "armed": True}), encoding="utf-8")
        arguments = ["--legacy-policy", str(policy)]
        hooks += f"nis.takeover.PORT = {port}"
    elif listener != "local":
        pairing.make_cert("inventory", [], tmp_path / "server")
        pairing.make_cert("printer", [], tmp_path / "client")
        arguments = ["--moonraker-bind", "127.0.0.1", "--server-cert", str(tmp_path / "server" / "cert.pem"),
                     "--server-key", str(tmp_path / "server" / "key.pem"),
                     "--client-ca", str(tmp_path / "client" / "cert.pem")]
        if listener == "nfc":
            arguments.append("--nfc-read-only")
    with _service(tmp_path, *arguments, hooks=hooks, port=port) as (process, _, _, log):
        time.sleep(0.5)     # several looks at an unchanged mode
        assert process.poll() is None, log.read_text(errors="replace")
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(20) == 1, log.read_text(errors="replace")


_NO_THREAD = (    # hook: once the test makes `no-threads`, no thread can be started (a unit at its TasksMax)
"""
import threading
def refuse(self):
    raise RuntimeError("can't start new thread")
def limit():
    while not (flags / "no-threads").exists():
        time.sleep(0.02)
    threading.Thread.start = refuse
    (flags / "limited").touch()
threading.Thread(target=limit, daemon=True).start()
""")

_LEAVE_FAILS_ONCE = (    # hook: the first ask for the stop raises in the watcher
"""
made = nis.create_app
def create(*args, on_store_moved, **kwargs):
    def once():
        if not (flags / "raised").exists():
            (flags / "raised").touch()
            raise RuntimeError("the stop was not asked for")
        return on_store_moved()
    return made(*args, on_store_moved=once, **kwargs)
nis.create_app = create
""")

_STUCK_POOL = (    # hook: a request that opens the store never returns, and holds its thread
"""
import threading
def never(store, method):
    def hang(*args, **kwargs):
        (flags / f"held-{threading.get_ident()}").touch()
        time.sleep(3600)
    return hang
nis._opened = never
""")

_STUCK_LOOP = (    # hook: a write holds up the event loop itself
"""
pooled = nis.run_in_threadpool
async def block(function, *args):
    if function.__name__ == "dispatch_admitted":
        (flags / "entered").touch()
        time.sleep(3600)
    return await pooled(function, *args)
nis.run_in_threadpool = block
""")

_FROZEN_AFTER_SEEN = (    # hook: once a look has found the change, the disk under the mode file answers nobody
"""
from spoolwarden import datastore_mode
look = nis._store_moved
def seen(in_database):
    moved = look(in_database)
    if moved:
        # the second is what the look of a Windows Hub asks
        datastore_mode._record_bytes = datastore_mode._flag_there = lambda path: time.sleep(3600)
    return moved
nis._store_moved = seen
""")

_LOOK_HANGS = (    # hook: once the test makes `freeze`, a look does not answer
"""
nis.LOOK_LIMIT = 3     # a look that answers can take over a second on a loaded box
look = nis._store_moved
def hang(in_database):
    if (flags / "freeze").exists():
        time.sleep(3600)
    return look(in_database)
nis._store_moved = hang
""")

_LOOK_KEEPS_FAILING = (    # hook: every look raises until the test makes `release`
"""
look = nis._store_moved
def fail(in_database):
    if not (flags / "release").exists():
        raise RuntimeError("the look failed")
    return look(in_database)
nis._store_moved = fail
""")

_PATIENT_OPEN = (    # hook: the first connection to the database is not given up within the test
"""
import psycopg
connect = psycopg.connect
def patient(*args, **kwargs):
    return connect(*args, **{**kwargs, "connect_timeout": 60})
psycopg.connect = patient
""")

_BLOCKED_LOG = (    # hook: the line of the hard end is never taken
"""
import logging
said = logging.Logger.error
def blocked(self, message, *args, **kwargs):
    if "it is ended now" in message:
        (flags / "blocked").touch()
        time.sleep(3600)
    said(self, message, *args, **kwargs)
logging.Logger.error = blocked
""")

_LATE_SEED = (    # hook: the start asks the database for the fields only once the test makes `release`
"""
seed = nis._seed_fields
def late(store, log):
    (flags / "seeding").touch()
    while not (flags / "release").exists():
        time.sleep(0.02)
    return seed(store, log)
nis._seed_fields = late
""")

_NO_SERVER = (    # hook: the application runs without a uvicorn server, and the interrupt stops nothing
"""
import uvicorn
def run(app, **options):
    async def serve():
        async with app.router.lifespan_context(app):
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            (flags / "serving").touch()
            await asyncio.sleep(3600)
    asyncio.run(serve())
uvicorn.run = run
""")


def _on_the_file_store(original, tmp_path) -> None:
    """The mode names the file store, and the two files are there."""
    if not WINDOWS:    # a Windows Hub's mode always does
        _write_mode(original, datastore_mode.HOME)
    else:
        (tmp_path / "flags" / "moved").unlink(missing_ok=True)
    if not (tmp_path / "inventory.db").exists():
        create_empty(tmp_path / "inventory.db")
        inventory_meta.create(tmp_path / inventory_meta.PATH.name)


@pytest.mark.parametrize("hangs", [False, True])
def test_a_mode_change_while_no_thread_can_be_started_ends_the_service(moved_pg, tmp_path,  # noqa: F811
                                                                       inventory_api, hangs):
    original = datastore_mode.read_mode().record
    _on_the_file_store(original, tmp_path)
    hooks = _NO_THREAD + (_FROZEN_DISK + _SHORT_LIMITS if hangs else "")
    with _service(tmp_path, hooks=hooks) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        if hangs:
            pool.submit(client.post, inventory_api + "vendor", json={"name": "half"})
            _until((flags / "entered").exists, "the write did not begin")
        time.sleep(0.5)     # several looks: the pool has the threads it needs
        (flags / "no-threads").touch()
        _until((flags / "limited").exists, "the limit was not set")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, None)
        if hangs:
            _ended_hard(process, log, started)
        else:
            assert process.wait(15) == 1, log.read_text(errors="replace")
            assert "names another inventory store" in log.read_text(errors="replace")


def test_a_watcher_that_meets_an_exception_looks_again_and_ends_the_service(moved_pg, tmp_path):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_LEAVE_FAILS_ONCE) as (process, _, _, log):
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(20) == 1, log.read_text(errors="replace")
    text = log.read_text(errors="replace")
    assert "it is looked at again" in text and "the stop was not asked for" in text


@pytest.mark.parametrize("held", ["log", "logging lock"])
def test_a_hard_end_does_not_wait_for_the_log(moved_pg, tmp_path, inventory_api, held):  # noqa: F811
    original = datastore_mode.read_mode().record
    _on_the_file_store(original, tmp_path)
    hooks = _FROZEN_DISK + _SHORT_LIMITS
    if held == "log":
        hooks += _BLOCKED_LOG
    else:    # the thread that hangs holds the lock of the logging module
        hooks = hooks.replace('(flags / "entered").touch()', 'import logging\n    logging._lock.acquire()\n'
                              '    (flags / "entered").touch()')
    with _service(tmp_path, hooks=hooks) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        pool.submit(client.post, inventory_api + "vendor", json={"name": "half"})
        _until((flags / "entered").exists, "the write did not begin")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, None)
        assert process.wait(20) == 1, log.read_text(errors="replace")
        took = time.monotonic() - started    # seconds from the mode change to the end
        assert 3.5 < took < 9, took
        assert held != "log" or (flags / "blocked").exists()


def test_a_service_without_a_uvicorn_server_is_ended_hard(moved_pg, tmp_path):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_NO_SERVER + _SHORT_LIMITS, listens=False) as (process, _, flags, log):
        _until((flags / "serving").exists, "the application did not start", 60)
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, datastore_mode.HOME)
        _ended_hard(process, log, started)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="freezes the server's processes")
def test_a_start_that_hangs_on_the_database_ends_within_both_limits(  # noqa: F811
        moved_pg, pg, tmp_path, inventory_api, pg_cluster, pg_db):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as connection:
        data = Path(connection.execute("SHOW data_directory").fetchone()[0])
    original = datastore_mode.read_mode().record
    frozen: list[int] = []    # the stopped processes, woken again whatever happens
    # the connection's own 5 s limit would end a start on a busy box before the hard end: it is put out of the way
    hooks = _LATE_SEED + _SHORT_LIMITS + _PATIENT_OPEN
    with _service(tmp_path, hooks=hooks, listens=False) as (process, port, flags, log):
        _until((flags / "seeding").exists, "the start did not reach the database", 60)
        try:
            for pid in _server_processes(data):
                os.kill(pid, signal.SIGSTOP)
                frozen.append(pid)
            (flags / "release").touch()
            time.sleep(0.5)
            assert not _listening(port)
            started = time.monotonic()    # when the mode changed
            _write_mode(original, datastore_mode.HOME)
            _ended_hard(process, log, started)
        finally:
            for pid in frozen:
                os.kill(pid, signal.SIGCONT)


def test_requests_that_hold_the_whole_thread_pool_do_not_hide_a_mode_change(moved_pg, tmp_path,  # noqa: F811
                                                                            inventory_api):
    original = datastore_mode.read_mode().record
    callers: list[socket.socket] = []    # one connection for each request, kept open
    with _service(tmp_path, hooks=_STUCK_POOL + _SHORT_LIMITS) as (process, port, flags, log):
        try:
            for _ in range(45):    # more than the 40 threads of the pool
                callers.append(socket.create_connection(("127.0.0.1", port)))
                callers[-1].sendall(f"GET {inventory_api}vendor HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            _until(lambda: len(list(flags.glob("held-*"))) >= 40, "the pool was not filled", 60)
            started = time.monotonic()    # when the mode changed
            _change_mode(tmp_path, original, datastore_mode.HOME)
            assert process.wait(20) == 1, log.read_text(errors="replace")
            assert time.monotonic() - started < 9, log.read_text(errors="replace")
        finally:
            for caller in callers:
                caller.close()
    assert "names another inventory store" in log.read_text(errors="replace")


def test_a_held_up_event_loop_does_not_hide_a_mode_change(moved_pg, tmp_path, inventory_api):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_STUCK_LOOP + _SHORT_LIMITS) as (process, port, flags, log), \
            _client(port) as client, ThreadPoolExecutor(1) as pool:
        pool.submit(client.post, inventory_api + "vendor", json={"name": "blocks"})
        _until((flags / "entered").exists, "the write did not begin")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, datastore_mode.HOME)
        _ended_hard(process, log, started)


def test_a_mode_file_that_stops_answering_after_the_change_was_seen_does_not_hold_the_end(  # noqa: F811
        moved_pg, tmp_path, inventory_api):
    original = datastore_mode.read_mode().record
    _on_the_file_store(original, tmp_path)
    # the first ask for the stop raises: the watcher comes round again with the mode file frozen
    hooks = _FROZEN_DISK + _SHORT_LIMITS + _LEAVE_FAILS_ONCE + _FROZEN_AFTER_SEEN
    with _service(tmp_path, hooks=hooks) as (process, port, flags, log), _client(port) as client, \
            ThreadPoolExecutor(1) as pool:
        pool.submit(client.post, inventory_api + "vendor", json={"name": "half"})
        _until((flags / "entered").exists, "the write did not begin")
        started = time.monotonic()    # when the mode changed
        _change_mode(tmp_path, original, None)
        _ended_hard(process, log, started)


def test_a_look_that_hangs_is_logged_once(moved_pg, tmp_path, inventory_api):  # noqa: F811
    with _service(tmp_path, hooks=_LOOK_HANGS) as (process, port, flags, log), _client(port) as client:
        time.sleep(1.0)     # several looks that answer
        assert "has not answered" not in log.read_text(errors="replace")
        (flags / "freeze").touch()
        _until(lambda: "has not answered" in log.read_text(errors="replace"), "the hanging look was not logged")
        time.sleep(1.0)     # several more checks of the same look
        assert log.read_text(errors="replace").count("has not answered") == 1
        assert client.get(inventory_api + "field/spool").status_code == 200
        assert process.poll() is None


def test_a_look_that_keeps_failing_is_logged_in_full_once_and_then_counted(moved_pg, tmp_path):  # noqa: F811
    original = datastore_mode.read_mode().record
    with _service(tmp_path, hooks=_LOOK_KEEPS_FAILING) as (process, _, flags, log):
        _until(lambda: " 64 times now" in log.read_text(errors="replace"), "the looks were not counted", 60)
        (flags / "release").touch()
        _change_mode(tmp_path, original, datastore_mode.HOME)
        assert process.wait(20) == 1, log.read_text(errors="replace")
    text = log.read_text(errors="replace")
    assert text.count("Traceback (most recent call last)") == 1, text
    counts = [int(line.split(" times now")[0].split()[-1]) for line in text.splitlines() if " times now" in line]
    assert counts == [2 ** n for n in range(1, len(counts) + 1)], text    # the gaps double


_LOOK_NAMES = ("mode-look", "mode-look-watch")    # the two threads of the look


def _look_threads() -> set[threading.Thread]:
    return {thread for thread in threading.enumerate() if thread.name in _LOOK_NAMES}


def _assert_left(before: set[threading.Thread]) -> None:
    """Fail when a look thread started since `before` does not leave."""
    for thread in _look_threads() - before:
        thread.join(5)
        assert not thread.is_alive(), f"{thread.name} is still there"


def test_a_look_that_ends_after_its_application_asks_for_no_stop(monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()    # the first look is under way; it may answer

    def look(in_database):
        if entered.is_set():
            return False
        entered.set()
        release.wait(20)
        return True    # the late answer: the mode names the other store

    monkeypatch.setattr(nis, "MOVED_CHECK", 0.02)
    monkeypatch.setattr(nis, "_store_moved", look)
    asked: list[str] = []    # which application was asked to stop
    before = _look_threads()
    with TestClient(nis.create_app(tmp_path / "inventory.db", on_store_moved=lambda: asked.append("first"))):
        assert entered.wait(10)
    first = _look_threads() - before    # still in its look
    with TestClient(nis.create_app(tmp_path / "inventory.db", on_store_moved=lambda: asked.append("second"))):
        release.set()
        for thread in first:
            thread.join(5)
            assert not thread.is_alive(), f"{thread.name} is still there"
    assert asked == []


def test_no_look_thread_is_left_after_the_application_ends(monkeypatch, tmp_path):
    monkeypatch.setattr(nis, "MOVED_CHECK", 0.02)
    monkeypatch.setattr(nis, "_store_moved", lambda in_database: False)
    before = _look_threads()
    with TestClient(nis.create_app(tmp_path / "inventory.db", on_store_moved=lambda: True)):
        assert len(_look_threads() - before) == 2
    _assert_left(before)


def test_a_second_look_thread_that_cannot_start_takes_the_first_with_it(monkeypatch, tmp_path):
    start = threading.Thread.start

    def refuse_the_look(thread):
        if thread.name == "mode-look":
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(nis, "MOVED_CHECK", 0.02)
    monkeypatch.setattr(threading.Thread, "start", refuse_the_look)
    before = _look_threads()
    with pytest.raises(RuntimeError, match="new thread"):
        with TestClient(nis.create_app(tmp_path / "inventory.db", on_store_moved=lambda: True)):
            pass
    _assert_left(before)


def _looks(monkeypatch, answers) -> mock.Mock:
    """Run the look's own loop over `answers`, one for each look (an exception is raised), and then one that finds the
    change; the log it wrote."""
    left = list(answers)    # the answers not yet given

    def look(in_database):
        if not left:
            return True
        answer = left.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(nis, "MOVED_CHECK", 0)
    monkeypatch.setattr(nis, "_store_moved", look)
    log, acted = mock.Mock(), []    # the look's log; one entry for each ask for the stop
    nis._look_at_mode(True, lambda: acted.append(True) or True, threading.Event(), [None], log)
    assert acted == [True]
    return log


@pytest.mark.parametrize("stretch,full,counts", [(3, 2, [2, 2]), (4, 1, [2, 4])],
                         ids=["a-long-good-time", "a-short-good-time"])
def test_the_failure_count_starts_again_after_a_long_good_time(monkeypatch, stretch, full, counts):
    monkeypatch.setattr(nis, "GOOD_STRETCH", stretch)
    failure = RuntimeError("the look failed")
    log = _looks(monkeypatch, [failure] * 3 + [False] * 3 + [failure] * 2)
    assert sum("exc_info" in call.kwargs for call in log.error.call_args_list) == full, log.error.call_args_list
    assert [call.args[1] for call in log.error.call_args_list if "exc_info" not in call.kwargs] == counts


def test_good_looks_between_failures_do_not_add_up_to_a_long_good_time(monkeypatch):
    monkeypatch.setattr(nis, "GOOD_STRETCH", 3)
    failure = RuntimeError("the look failed")
    log = _looks(monkeypatch, [failure, False, False] * 2 + [failure])
    assert sum("exc_info" in call.kwargs for call in log.error.call_args_list) == 1, log.error.call_args_list


class _Unprintable(Exception):
    """An exception whose text cannot be made."""

    def __str__(self):
        raise ValueError("no text")


def test_an_exception_whose_text_cannot_be_made_does_not_end_the_look(monkeypatch):
    log = _looks(monkeypatch, [_Unprintable()] * 3)    # _looks fails unless the change is then acted on
    assert log.error.called
