"""RTA-X0332: the inventory errors of the API and of the Weigh Station's screen name the Hub's built-in inventory, not
the Spoolman service the 0.8 program no longer runs. The error codes stay as the clients know them."""
from __future__ import annotations

import json

import anyio
import pytest

from spoolwarden.api import middleware, routes_intake
from spoolwarden.inventory_client import InventoryError

OLD_SERVICE = "spoolman"        # the removed service's name, as the stale texts wrote it (any case)


@pytest.mark.parametrize("err", [InventoryError("unreachable", status=None), InventoryError("spool 7", status=404)])
def test_x0332_api_inventory_errors_do_not_name_the_removed_service(err):
    body = json.loads(middleware._to_response(err).body)
    assert body["message"] and OLD_SERVICE not in body["message"].lower()


def test_x0332_the_unreachable_code_stays():
    body = json.loads(middleware._to_response(InventoryError("unreachable", status=None)).body)
    assert body["error"] == "spoolman_unreachable"


def test_x0332_the_weigh_stations_screen_does_not_name_the_removed_service(monkeypatch):
    monkeypatch.setattr(routes_intake, "_authed", lambda endpoint: endpoint)

    async def fails(request):
        raise InventoryError("unreachable", status=None)

    r = anyio.run(routes_intake._flow(fails), None)
    display = json.loads(r.body)["display"]
    assert display and not any(OLD_SERVICE in line.lower() for line in display)
