"""Old names of the inventory client, kept as aliases through 0.8.x (plan 4): the implementation is `inventory_client`."""
from __future__ import annotations

from .inventory_client import EXTRA_FIELDS, InventoryClient, InventoryError

Spoolman = InventoryClient       # the Hub-side client under its old name
SpoolmanError = InventoryError   # the client's error under its old name

__all__ = ["EXTRA_FIELDS", "InventoryClient", "InventoryError", "Spoolman", "SpoolmanError"]
