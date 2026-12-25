"""Usage mends of the full review: open deductions are not reported as failed writes (D1), a Klipper printer's waiting
jobs are tried again every round (C4) and a gap in its history is passed on the owner's word (D3), refused jobs can be
marked as seen and go with their printer (C5), a job number Moonraker gives again is another job (D4), and a rollback
names the deductions that wait for an answer (B14)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import ni6_fakes
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import config, event_sink, inventory_migration, status, updates
from spoolwarden.api import routes_inventory
from spoolwarden.api.router import mount_routes
from spoolwarden.bridge import registry, settlement, usage
from spoolwarden.bridge.klipper import usage as kusage
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.inventory_client import InventoryError
from test_ni6_console import env, fresh  # noqa: F401  (fixture)
from test_updates import Runner, _cfg, key, srv  # noqa: F401  (fixtures)
from test_updates import env as update_env  # noqa: F401  (fixture)
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t03_6 import History, _count, _job, _left, _plan, service  # noqa: F401  (fixture)

PRINTER = "ender"       # a Klipper printer of the Hub
START = 1_800_000_000   # when its first job began, unix seconds


def _rows_in_ledger(pg_role_conn, job=None):
    return _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = %s"
                  " AND source_kind = 'moonraker' AND (%s::text IS NULL OR job = %s)", PRINTER, job, job)


def _leave_waiting(monkeypatch, job):
    """The job ends while the inventory is away: the printer waits for a catch-up."""
    with monkeypatch.context() as away:
        away.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
        assert kusage.record(PRINTER, job, None, client=History(job)) is None
    assert kusage.is_waiting(PRINTER)


def _round(monkeypatch, history):
    """One 5-minute round, wired as the Hub wires it, with a Klipper family whose printer has this history."""
    from spoolwarden import __main__ as hub

    monkeypatch.setattr(event_sink, "set_sink", lambda sink: None)
    monkeypatch.setattr(event_sink, "set_weight_hook", lambda hook: None)
    family = KlipperFamily(None)
    family._conns[PRINTER] = SimpleNamespace(client=history, state="connected")
    _, loop = hub.event_parts(None, klipper=family)
    loop._rows = loop.build_wake = None
    loop.tick()


def _api():
    return TestClient(Starlette(routes=mount_routes(routes_inventory.ROUTES)))


# ------------------------------------------------------------------------------------------------------------- D1

def test_an_open_or_repeated_deduction_is_not_reported_as_a_failed_write(env, monkeypatch, tmp_path):  # noqa: F811
    real = inventory_migration.failed_usage
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(inventory_migration, "failed_usage", real)
    ni6_fakes.answers(monkeypatch)
    monkeypatch.setattr(registry, "peek", lambda: {"P": SimpleNamespace(name="P1S")})
    entries = [{"job": "lost-answer", "grams": 3.0, "at": "2026-12-20T10:00:00Z", "error": "deduction_uncertain"},
               {"job": "twice", "grams": None, "at": "2026-12-20T10:01:00Z", "error": "print_repeated"},
               {"job": "twice-too", "grams": 2.0, "at": "2026-12-20T10:02:00Z", "error": "settlement_failed",
                "why": "print_repeated"},
               {"job": "broke", "grams": 4.0, "at": "2026-12-20T10:03:00Z", "error": "settlement_failed"}]
    monkeypatch.setattr(usage, "entries", lambda serial, days, **kw: entries)
    rows = {r.key: r for r in status.inventory_rows(config.load(), frozenset({"server"}))}
    failed, unconfirmed = rows["hub.failed-usage"], rows["hub.open-usage"]
    assert failed.text.startswith("1 ") and "4 g" in rows["hub.failed-usage.0"].text and "hub.failed-usage.1" not in rows
    assert unconfirmed.text.startswith("1 ") and "3 g" in rows["hub.open-usage.0"].text
    assert "do not add" in unconfirmed.fix
