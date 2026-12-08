"""The inventory settings a 0.8.0 Hub has (what `modules.set_mode({}, ...)` writes), for tests that build a Hub's settings
by hand: settings with no backend and the Hub feature on are a 0.7.x file, which the Hub refuses (`inventory_backends`)."""
from __future__ import annotations

from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.modules import MODULES

NATIVE = {"inventory_backend": "native", "spoolman_url": NATIVE_URL, "inventory_url": NATIVE_URL}  # the built-in inventory's three keys


def native_at(url):
    """The settings of a 0.8.0 Hub whose built-in inventory answers at `url` (a test fake: see `fake_inventory`)."""
    return {**NATIVE, "spoolman_url": url, "inventory_url": url}


def hub_modules(on):
    """The `modules` map of a 0.8.0 Hub that has `on` switched on: it never writes the old inventory module."""
    return {n: n in on and n != "spoolman" for n in MODULES}
