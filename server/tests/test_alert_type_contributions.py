"""Module-owned operational alert definitions and security boundaries."""
from types import SimpleNamespace

import pytest
from spoolwarden import alerts, event_kinds
from spoolwarden.core import plugins


def test_extension_alert_roundtrip(monkeypatch):
    kind = event_kinds.Kind("extension.extra.hot", ("warn",))
    spec = alerts.AlertType("extension.extra.heat", "Heat", (kind.name,))
    plugin = SimpleNamespace(trusted=True, event_specs=(kind,), alert_types=(spec,), alert_predicates=())
    monkeypatch.setattr(plugins, "discover_plugins", lambda **kw: {"extra": plugin})
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda: (plugin,))
    settings = alerts.defaults()
    assert not settings["types"][spec.key]
    settings["types"][spec.key] = True
    restored = alerts.from_xml(alerts.to_xml(settings))
    assert alerts.is_alert({"kind": kind.name}, restored)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda: ())
    assert not alerts.is_alert({"kind": kind.name}, restored)
    assert alerts.from_xml(alerts.to_xml(restored))["types"][spec.key]


def test_security_predicate_rejected():
    with pytest.raises(ValueError):
        alerts.build_predicate_registry((("auth.login", lambda event, settings: False),))
