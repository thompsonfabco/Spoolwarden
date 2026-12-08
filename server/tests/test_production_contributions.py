"""Trusted module contributions are reachable from ordinary domain entry points."""
from types import SimpleNamespace

from spoolwarden import orders_import, alerts
from spoolwarden.core import plugins


def test_production_order_parser(monkeypatch):
    plugin = SimpleNamespace(order_parsers=(("vendor", lambda raw: [{"seller": raw, "weight_g": 1000}]),))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda: (plugin,))
    assert orders_import.parse_orders("Vendor", "vendor")[0]["seller"] == "Vendor"


def test_production_alert_predicate(monkeypatch):
    plugin = SimpleNamespace(alert_predicates=(("print.finished", lambda event, settings: False),))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda: (plugin,))
    settings = alerts.defaults()
    settings["types"]["finished"] = True
    assert not alerts.is_alert({"kind": "print.finished"}, settings)


def test_external_module_contributions_are_stripped():
    plugin = plugins.HubPlugin(meta=plugins.ModuleMeta("extra", "Extra", ""),
                               order_parsers=(("x", lambda raw: []),),
                               usage_readers=(("x", lambda pid, days: []),),
                               alert_predicates=(("x", lambda event, cfg: True),))
    untrusted = plugins._clone_with_trust(plugin, trusted=False)
    assert not untrusted.order_parsers and not untrusted.usage_readers and not untrusted.alert_predicates
