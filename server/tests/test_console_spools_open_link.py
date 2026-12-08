"""The console Spools page offers "Open inventory" only when Spoolman is the inventory: a Hub on its own inventory sends no address."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden.setup_console import spools_tab

REQUEST = SimpleNamespace(url=SimpleNamespace(hostname="hub.example"))  # the caller's view of the Hub


@pytest.mark.parametrize("cfg,expected", [
    ({"inventory_backend": "native", "spoolman_url": "http://127.0.0.1:7912"}, None),  # native: no link, even with a stale address
    ({"inventory_backend": "native", "spoolman_url": "http://far.example:7912"}, None),
    ({"inventory_backend": "spoolman", "spoolman_url": "http://127.0.0.1:7912"}, "http://hub.example:7912"),
    ({"inventory_backend": "spoolman", "spoolman_url": "http://far.example:7912"}, "http://far.example:7912"),
    ({"spoolman_url": "http://far.example:7912"}, "http://far.example:7912"),  # 0.7.x file: no backend key
])
def test_open_inventory_address_only_for_spoolman(monkeypatch, cfg, expected):
    monkeypatch.setattr(config, "load", lambda: cfg)
    assert spools_tab._spoolman_url(REQUEST) == expected
