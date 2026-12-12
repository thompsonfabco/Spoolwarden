"""RTA-X0332: the inventory errors of the API and of the Weigh Station's screen name the Hub's built-in inventory, not
the old inventory service the 0.8 program no longer runs. The error codes stay as the clients know them."""
from __future__ import annotations

import json

import anyio

from spoolwarden.api import middleware, routes_intake
from spoolwarden.inventory_client import InventoryError


def test_x0332_an_inventory_that_does_not_answer_is_named_as_the_hubs():
    body = json.loads(middleware._to_response(InventoryError("unreachable", status=None)).body)
    assert body["message"] == ("The inventory does not answer; check the Hub's inventory service: "
                               "sudo spoolwarden status")


def test_x0332_a_spool_not_found_is_not_found_in_the_inventory():
    body = json.loads(middleware._to_response(InventoryError("spool 7", status=404)).body)
    assert body["error"] == "not_found" and body["message"] == "not found in the inventory: spool 7"


def test_x0332_the_weigh_stations_screen_says_the_inventory_is_down(monkeypatch):
    monkeypatch.setattr(routes_intake, "_authed", lambda endpoint: endpoint)

    async def fails(request):
        raise InventoryError("unreachable", status=None)

    r = anyio.run(routes_intake._flow(fails), None)
    assert json.loads(r.body)["display"] == ["Inventory down", "try again"]
