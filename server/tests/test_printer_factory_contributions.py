"""Printer factory contributions are constructed only from enabled trusted descriptors."""
from types import SimpleNamespace

import pytest
from spoolwarden import __main__ as server
from spoolwarden.core import plugins


def test_factory_activation(monkeypatch):
    provider = object()
    plugin = SimpleNamespace(printer_factories=(("extra", lambda sm, cfg: provider),))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (plugin,))
    assert server.extra_printer_providers(None, {}) == {"extra": provider}


def test_builtin_factory_cannot_be_replaced(monkeypatch):
    plugin = SimpleNamespace(printer_factories=(("bambu", lambda sm, cfg: object()),))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (plugin,))
    with pytest.raises(ValueError):
        server.extra_printer_providers(None, {})
