"""T03-5: the native service and apply on PostgreSQL: the store chosen by mode (AT03-7), no file of the inventory opened
with the database away (AT03-6), the maintenance window (AT03-11) and requests kept before a restore (D457, AT03-12)."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401  (fixtures)
from spoolwarden import moved_store, native_inventory_service as nis, update_preflight
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider, window
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory
from test_w01_t03_4 import pg  # noqa: F401  (fixture)


class Away:
    """A PostgreSQL store whose database does not answer."""

    backend = "postgresql"                  # as the real provider
    unavailable = (StoreUnavailable,)       # as the real provider
    rejected = ()                           # nothing reaches a constraint

    def open(self):
        raise StoreUnavailable("no database", reason="test")

    open_reads = open_read_only = open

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
