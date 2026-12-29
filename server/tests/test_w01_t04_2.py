"""T04-2: the inventory side stores read and write their tables once the Hub has moved (AT04-2)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import inventory_api_clients, inventory_migration, moved_store, shopping_list, storage, usage_cost
from spoolwarden.enterprise.store import drill, named_lock
from spoolwarden.enterprise.store.types import DrillResult
from spoolwarden.inventory import advice, recalls

FILAMENT = {"id": 1, "name": "PLA", "material": "PLA", "vendor": {"id": 2, "name": "Acme"}}  # one product to record about


def test_pg_shopping_policy_keeps_its_revision(moved_pg):
    body = {"unit": "spools", "target": 2, "revision": 0}
    shopping_list.save("auth", FILAMENT, body)
    assert shopping_list.policies("auth")["1"]["revision"] == 1
    with pytest.raises(shopping_list.RevisionConflict):
        shopping_list.save("auth", FILAMENT, body)
    assert shopping_list.policies("other") == {}


def test_pg_currency_is_per_inventory(moved_pg):
    assert usage_cost.inventory_currency("auth") is None
    assert usage_cost.inventory_currency("auth", "EUR") == "EUR"
    assert usage_cost.inventory_currency("auth") == "EUR" and usage_cost.inventory_currency("other") is None


def test_pg_recalls_and_groups_keep_their_documents(moved_pg):
    recalls.update("auth", {1: FILAMENT}, {"revision": 0, "filament_id": 1, "date": "2026-01-02", "scope": "product",
                                           "source": "maker"})
    assert len(recalls.view("auth", [], {1: FILAMENT})["rules"]) == 1
    assert advice.policy("auth")[1]["revision"] == 0
    advice.revise("auth", {1: FILAMENT}, {"name": "g", "revision": 0, "remove": True})
    assert advice.policy("auth")[1]["revision"] == 1


def test_pg_locations_round_trip(moved_pg):
    assert storage.load() is None
    first = storage.migrate({})
    storage.save(first, before=first)
    assert [x.name for x in storage.load().locations] == [x.name for x in first.locations]


def test_pg_follow_changes_are_kept_until_their_batch_is_dropped(moved_pg):
    inventory_migration.queue_follow("p1", "add")
    inventory_migration.queue_follow("p2", "remove")
    assert inventory_migration.take_follow_queue() == [("p1", True), ("p2", False)]
    inventory_migration.queue_follow("p3", "add")
    assert inventory_migration.take_follow_queue() == [("p1", True), ("p2", False)]
    inventory_migration.drop_follow_batch()
    assert inventory_migration.take_follow_queue() == [("p3", True)]
    inventory_migration.drop_follow_batch()
    for pid in ("p4", "p5"):
        inventory_migration.queue_follow(pid, "remove")     # one waiting removal stands for every later one
    assert inventory_migration.take_follow_queue() == [("p4", False)]


def test_pg_client_list_is_read_by_the_listener(moved_pg):
    listed = inventory_api_clients.ClientList(None, (inventory_api_clients.Client("192.168.1.40", "tool", "read"),))
    inventory_api_clients.save(listed)
    assert inventory_api_clients.read(process="inventory") == listed


def test_pg_drill_result_is_stored(moved_pg):
    result = DrillResult(ok=True, at=datetime(2026, 1, 2, tzinfo=timezone.utc), duration_s=1.5,
                         failures_in_a_row=0, reason="", removed_by_never_wider={"policy.role_grant": 1})
    drill._save_last_result(result)
    assert drill.last_result() == result


def test_an_unreachable_database_admits_no_client_and_shows_no_drill(moved_unreachable):
    assert inventory_api_clients.read() == inventory_api_clients.EMPTY
    assert drill.last_result() is None
    with pytest.raises(OSError):
        shopping_list.policies("auth")


def test_pg_waiting_follow_is_run_without_a_queue_file(moved_pg, monkeypatch):
    applied = []  # the change batches the job handed to the listener
    monkeypatch.setattr(inventory_migration, "FOLLOW_SETTLE_S", 0)
    monkeypatch.setattr(inventory_migration.takeover, "follow_printers", lambda cfg, changes: applied.append(changes) or [])
    inventory_migration.queue_follow("p1", "add")
    assert inventory_migration.follow_waiting()
    assert inventory_migration.run_pending() == 0
    assert applied == [[("p1", True)]] and not inventory_migration.follow_waiting()


def test_pg_unreadable_location_list_is_kept_when_overwritten(moved_pg):
    first = storage.migrate({})
    with moved_store.transaction("I08") as tx:
        storage._records().put(tx, {"singleton": True, "document": {"xml": "<broken"}})
    storage.save(first)
    with moved_store.reading() as tx:
        assert storage._records().get(tx, True)["document"]["unreadable"] == "<broken"


def test_an_unreachable_database_puts_no_other_location_list_in_force(moved_unreachable):
    with pytest.raises(storage.Unanswered):
        storage.current()
    assert "PostgreSQL" in storage.checks_row()["fix"]


HUB_NAMES = "I06 I08 I18 M03 M08 M13 M14 M15 M19 M20 S10 S12 S13 S14 S15 firstrun languages selection vapid voice"  # the seeded names of ops.hub_lock


@pytest.mark.parametrize(("role", "table", "names"), [
    ("service_w", "ops.hub_lock", HUB_NAMES),
    ("helper_w", "ops.hub_lock", HUB_NAMES),
    ("inventory_w", "inventory.named_lock", "field rating"),
    ("helper_w", "inventory.named_lock", "field rating"),
])
def test_pg_each_role_takes_its_named_locks(pg_role_conn, role, table, names):
    with pg_role_conn(role) as connection, connection.cursor() as cursor:
        for name in names.split():
            named_lock.take(cursor, table, name)


@pytest.mark.parametrize(("role", "table", "name"), [
    ("service_w", "inventory.named_lock", "field"),
    ("inventory_w", "ops.hub_lock", "I06"),
])
def test_pg_a_role_cannot_take_the_other_sides_lock(pg_role_conn, role, table, name):
    from psycopg import errors

    with pg_role_conn(role) as connection, connection.cursor() as cursor, pytest.raises(errors.InsufficientPrivilege):
        named_lock.take(cursor, table, name)


def test_every_lock_name_in_the_hub_code_is_seeded():
    package = Path(moved_store.__file__).parent  # the installed package's sources
    used = {name for source in package.rglob("*.py")
            for name in re.findall(r"moved_store\.(?:transaction|lock)\((?:\w+, )?f?[\"']([^\"']+)[\"']",
                                   source.read_text(encoding="utf-8"))}
    assert used and used <= set(HUB_NAMES.split())


def test_a_restore_keeps_the_seeded_lock_rows_and_does_not_refuse_them():
    from spoolwarden.enterprise.store.restore import models, pg_dump_restore

    locks = {("ops", "hub_lock"), ("inventory", "named_lock")}  # the tables of migration 0067
    assert locks <= set(models._SEEDED_TABLES)
    assert not locks & set(pg_dump_restore._schema_only_tables())
