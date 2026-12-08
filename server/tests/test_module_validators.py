"""Module-owned configuration validators retain central trust enforcement."""
from dataclasses import replace

import pytest

from spoolwarden import modules
from spoolwarden.core.plugins import HubPlugin, ModuleMeta, _clone_with_trust


def test_validator_runs_only_for_enabled_trusted_module(monkeypatch):
    calls = []

    def validator(cfg):
        calls.append(cfg)
        cfg["mutated"] = True

    plugin = HubPlugin(meta=ModuleMeta("orders", "Orders", ""), trusted=True,
                       config_validators=(validator,))
    monkeypatch.setattr(modules, "discover_plugins", lambda **kw: {"orders": plugin})
    cfg = {}
    modules._validate_module_config(cfg, frozenset())
    assert not calls
    modules._validate_module_config(cfg, frozenset({"orders"}))
    assert len(calls) == 1 and cfg == {}
    monkeypatch.setattr(modules, "discover_plugins",
                        lambda **kw: {"orders": replace(plugin, trusted=False)})
    modules._validate_module_config(cfg, frozenset({"orders"}))
    assert len(calls) == 1


def test_untrusted_descriptor_cannot_contribute_validators():
    plugin = HubPlugin(meta=ModuleMeta("extra", "Extra", ""),
                       config_validators=(lambda cfg: None,))
    assert _clone_with_trust(plugin, trusted=False).config_validators == ()
    assert _clone_with_trust(plugin, trusted=True).config_validators == plugin.config_validators


def test_orders_validation_is_contributed():
    from spoolwarden.plugins.orders.plugin import PLUGIN
    with pytest.raises(modules.ModuleError, match="orders.file"):
        PLUGIN.config_validators[0]({})
