"""Extension families must not accidentally execute legacy printer operations."""
from types import SimpleNamespace

import pytest
from spoolwarden import demo
from spoolwarden.api import routes_bridge
from spoolwarden.bridge import family, registry


def test_extension_operation_dispatch(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    provider = SimpleNamespace(usage=lambda pid, days: [pid, days])
    printers = family.Printers(providers={"extra": provider})
    monkeypatch.setattr(registry, "load", lambda: {"p": SimpleNamespace(family="extra")})
    assert routes_bridge._extension_method(printers, "p", "usage")("p", 2) == ["p", 2]
    with pytest.raises(family.NotSupported):
        routes_bridge._extension_method(printers, "p", "clear")
    with pytest.raises(family.NotSupported):
        routes_bridge._bambu_only("p")
    with pytest.raises(family.NotSupported):
        routes_bridge._builtin_only("p")


def test_unavailable_extension_fails_closed(monkeypatch):
    monkeypatch.setattr(registry, "load", lambda: {"p": SimpleNamespace(family="extra")})
    with pytest.raises(family.ModuleOff):
        routes_bridge._extension_method(family.Printers(), "p", "usage")


def test_extension_operation_blocked_in_demo(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: True)
    provider = SimpleNamespace(usage=lambda *args: pytest.fail("real provider called"))
    printers = family.Printers(providers={"extra": provider})
    monkeypatch.setattr(registry, "load", lambda: {"p": SimpleNamespace(family="extra")})
    with pytest.raises(family.ModuleOff):
        routes_bridge._extension_method(printers, "p", "usage")


def test_extension_catalogue_is_advisory_and_demo_safe(monkeypatch):
    from spoolwarden import demo
    monkeypatch.setattr(demo, "is_on", lambda: False)
    printers = family.Printers(providers={"extra": SimpleNamespace(discover=lambda: [], onboard=lambda x: None)})
    assert printers.extension_catalogue() == [{"family": "extra", "operations": ["discover", "onboard"]}]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert printers.extension_catalogue() == []
