"""A label scan (`GET /s/{number}`) on a converted Hub with PostgreSQL: it opens a number used once, refuses a reused
one, and answers 503, never 500 and never the spool, when the reuse check cannot be made."""
from __future__ import annotations

from types import SimpleNamespace

import psycopg
import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, datastore_mode, inventory_backends, inventory_port, labels, moved_store, pairing, spool_reuse
from spoolwarden.bridge import registry, usage, usage_ledger
from spoolwarden.inventory_client import InventoryError
from test_w01_guest_reads import HOME, hub_store, inventory  # noqa: F401  (fixtures)

pytestmark = pytest.mark.datastore_record     # each test binds its own converted database

NOBODY = "http://127.0.0.1:9"     # an address where no inventory service listens


def _scan(inventory, monkeypatch):
    monkeypatch.setattr(moved_store, "_NAMED", "service")
    pairing.make_cert("hub.local", ["127.0.0.1"], config.paths().etc)
    with TestClient(api.create_app(sm=inventory), base_url="https://hub.local:8710", client=(HOME, 50000),
                    raise_server_exceptions=False, follow_redirects=False) as client:
        return client.get("/s/1")


@pytest.mark.parametrize("rows, status", [([], 302), ([{"spool_id": 1, "spool_registered": "2000-01-01T00:00:00Z"}], 404)])
def test_a_scan_opens_a_number_used_once_and_refuses_a_reused_one(hub_store, inventory, monkeypatch, rows, status):  # noqa: F811
    monkeypatch.setattr(usage_ledger, "rows", lambda *_a: [])      # the fake inventory keeps no usage ledger
    monkeypatch.setattr(spool_reuse, "usage_entries", lambda: iter(rows))
    assert _scan(inventory, monkeypatch).status_code == status


def test_a_scan_with_the_usage_ledger_unreachable_is_a_503(hub_store, inventory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", NOBODY)
    r = _scan(inventory, monkeypatch)
    assert r.status_code == 503 and r.json()["message"] == labels.TEXT_INVENTORY_DOWN


@pytest.mark.parametrize("read", ["records", "usage"])
def test_a_scan_with_the_database_unreadable_is_a_503(hub_store, inventory, monkeypatch, read):  # noqa: F811
    def away(*_a, **_kw):
        raise moved_store.Unreachable(reason="connect_failed")

    if read == "records":
        monkeypatch.setattr(spool_reuse, "records", away)
    else:
        monkeypatch.setattr(usage_ledger, "rows", away)
    r = _scan(inventory, monkeypatch)
    assert r.status_code == 503 and "location" not in r.headers and r.json()["error"] == "ent_db_unavailable"


def _both(inventory, monkeypatch, fault=lambda: None):
    """The answers of a scan and of the phone app's number-only label, before and after `fault`."""
    monkeypatch.setattr(moved_store, "_NAMED", "service")
    pairing.make_cert("hub.local", ["127.0.0.1"], config.paths().etc)
    token = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('phone'))}"}
    with TestClient(api.create_app(sm=inventory), base_url="https://hub.local:8710", client=(HOME, 50000),
                    raise_server_exceptions=False, follow_redirects=False) as client:
        ask = lambda: (client.get("/s/1"), client.get("/api/spools/1?label=number", headers=token))  # noqa: E731
        assert [r.status_code for r in ask()] == [302, 200]
        fault()
        return ask()


def _damage():
    datastore_mode.record_path().write_bytes(b"<x/>")
    datastore_mode.forget_cache()


def _move_under_way():
    record = datastore_mode.parse(datastore_mode.record_path().read_bytes())
    with datastore_mode.record_lock():
        datastore_mode.write_record(datastore_mode.transition(record, datastore_mode.MIGRATING, earlier_mode=record.mode))
    datastore_mode.forget_cache()


@pytest.mark.parametrize("fault, reason", [(_damage, None), (_move_under_way, "migrating")])
def test_both_routes_answer_a_database_mode_refusal(hub_store, inventory, monkeypatch, fault, reason):  # noqa: F811
    monkeypatch.setattr(usage_ledger, "rows", lambda *_a: [])
    scan, phone = _both(inventory, monkeypatch, fault)
    assert [scan.status_code, phone.status_code] == [503, 503] and "location" not in scan.headers
    assert scan.json()["reason"] == phone.json()["reason"] and (reason is None or scan.json()["reason"] == reason)
    assert str(datastore_mode.record_path()) not in scan.text


def test_a_scan_answers_a_refusal_the_inventory_service_sends(hub_store, inventory, monkeypatch):  # noqa: F811
    refused = datastore_mode.DatastoreRefused("migrating", "/private/store", mode=datastore_mode.MIGRATING)

    def get_spool(_number):
        raise InventoryError("/private/store", 503, datastore_mode.refusal_fields(refused))

    monkeypatch.setattr(inventory_port, "inventory_provider", lambda _sm: SimpleNamespace(get_spool=get_spool))
    r = _scan(inventory, monkeypatch)
    assert r.status_code == 503 and r.json()["reason"] == "migrating" and "/private/store" not in r.text


def test_a_scan_with_a_right_revoked_is_a_503_and_asks_nobody_to_sign_in(hub_store, inventory, request, monkeypatch):  # noqa: F811
    monkeypatch.setattr(usage_ledger, "rows", lambda *_a: [])
    database, cluster = request.getfixturevalue("pg_hub_db"), request.getfixturevalue("pg_cluster")

    def revoke():
        with psycopg.connect(cluster.conninfo(dbname=database, user="postgres"), autocommit=True) as own:
            for (table,) in own.execute("SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
                                        "WHERE schemaname = 'intake'").fetchall():
                own.execute(f"REVOKE ALL ON {table} FROM PUBLIC, sw_service_r, sw_service_w")

    scan, _ = _both(inventory, monkeypatch, revoke)
    assert scan.status_code == 503 and "location" not in scan.headers and scan.json()["error"] == "ent_db_unavailable"


def _refused_on_both(inventory, monkeypatch, fault):
    scan, phone = _both(inventory, monkeypatch, fault)
    assert [scan.status_code, phone.status_code] == [503, 503] and "location" not in scan.headers
    assert scan.json()["error"] == phone.json()["error"] == "ent_db_unavailable"


@pytest.mark.parametrize("error", [usage.UsageError("bad"), PermissionError("usage")], ids=["corrupt", "denied"])
@pytest.mark.parametrize("family", ["klipper", "bambu"])
def test_both_routes_refuse_while_a_printer_s_usage_cannot_be_read(hub_store, inventory, monkeypatch, family, error):  # noqa: F811
    if family == "klipper":
        registry.add_klipper("Voron", "voron.example.com", 7125)
    else:
        registry.add_bambu("01P00A000000000", "Study", "X1C", "192.0.2.40", "12345678")
    monkeypatch.setattr(usage_ledger, "rows", lambda *_a: [])

    def unreadable(*_a):
        raise error

    _refused_on_both(inventory, monkeypatch, lambda: monkeypatch.setattr(usage_ledger, "rows", unreadable))


def test_both_routes_refuse_a_damaged_record_of_recently_added(hub_store, inventory, request, monkeypatch):  # noqa: F811
    monkeypatch.setattr(usage_ledger, "rows", lambda *_a: [])
    database, cluster = request.getfixturevalue("pg_hub_db"), request.getfixturevalue("pg_cluster")

    def damage():
        with psycopg.connect(cluster.conninfo(dbname=database, user="postgres"), autocommit=True) as own:
            own.execute("INSERT INTO intake.history_record (record_id, published_at, version, body) "
                        "VALUES ('0123456789ab', now(), 1, '\"x\"')")

    _refused_on_both(inventory, monkeypatch, damage)
