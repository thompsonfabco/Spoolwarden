"""Contributed filament-system adapters are recognized by configuration validation."""
from types import SimpleNamespace

import pytest
from spoolwarden.bridge.klipper import adapters, hardware
from spoolwarden.core import plugins


def test_configured_adapter(monkeypatch):
    class Extra(adapters.Adapter):
        name = "extra"

    adapter = Extra()
    monkeypatch.setattr(plugins, "enabled_trusted_plugins",
                        lambda: (SimpleNamespace(klipper_adapters=(adapter,)),))
    assert adapters.get("extra") is adapter
    assert hardware._adapter_name("extra") == "extra"


def test_unknown_adapter_is_rejected(monkeypatch):
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda: ())
    with pytest.raises(ValueError):
        hardware._adapter_name("unknown")
