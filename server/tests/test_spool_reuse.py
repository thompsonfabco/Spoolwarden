"""A spool number that belonged to another spool before: what Recently added and the usage log still name is not taken
for the spool that has the number now."""
import asyncio
from types import SimpleNamespace

import pytest
from test_labels import FakeSm, kit_client, spool

from spoolwarden import intake_history, inventory, inventory_port, labels
from spoolwarden.api import routes_spools

BEFORE = "2020-01-01T00:00:00Z"     # earlier than the fake spool's `registered`
AFTER = "2027-01-01T00:00:00Z"      # later than it


def remembered(monkeypatch, number, at):
    """Recently added holds one record that saved spool `number` at `at`."""
    record = {"at": at, "saved": [{"spool_ids": [number]}]}
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ["r1"])
    monkeypatch.setattr(intake_history, "_load", lambda rid: record)


def test_a_number_only_label_of_a_reused_number_does_not_open_the_new_spool(monkeypatch):
    remembered(monkeypatch, 214, BEFORE)
    r = kit_client(FakeSm(spool(214)))[0].get("/s/214")
    assert r.status_code == 404 and r.json()["error"] == "number_reused"


def test_a_number_only_label_of_a_number_used_once_opens_its_spool(monkeypatch):
    remembered(monkeypatch, 214, AFTER)
    assert kit_client(FakeSm(spool(214)))[0].get("/s/214").status_code == 302


@pytest.mark.parametrize("entry, named", [
    ({"at": BEFORE}, False),
    ({"ended": 1577836800.0}, False),
    ({"at": AFTER, "spool_registered": BEFORE}, False),
    ({"at": AFTER}, True),
    ({"at": BEFORE, "spool_registered": "2026-11-12T14:05:03Z"}, True),
])
def test_the_usage_log_names_a_spool_only_on_its_own_entries(entry, named):
    got = inventory.with_spools([{"spool_id": 214, **entry}], FakeSm(spool(214)))[0]
    assert got["spool_id"] == 214 and (got["spool"] is not None) is named


@pytest.mark.parametrize("query, status", [({"label": "number"}, 404), ({}, 200)])
def test_the_app_asking_for_a_number_only_label_is_refused_a_reused_number(monkeypatch, query, status):
    remembered(monkeypatch, 214, BEFORE)
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: SimpleNamespace(get_spool=lambda _id: spool(214)))
    monkeypatch.setattr(routes_spools.inventory, "spool_view", lambda s: {"location": None})
    monkeypatch.setattr(labels, "_generation", lambda cfg: "gen")
    monkeypatch.setattr(labels, "reference", lambda *a: "ref")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(sm=None))),
                              path_params={"id": 214}, query_params=query)
    assert asyncio.run(routes_spools.spool_get(request)).status_code == status
