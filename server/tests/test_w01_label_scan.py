"""A label scan (`GET /s/{number}`) on a converted Hub with PostgreSQL: it opens a number used once, refuses a reused
one, and answers 503, never 500 and never the spool, when the reuse check cannot be made."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, inventory_backends, labels, moved_store, pairing, spool_reuse
from spoolwarden.bridge import usage_ledger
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
