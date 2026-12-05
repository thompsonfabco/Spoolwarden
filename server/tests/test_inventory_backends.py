"""Backend selection, compatibility and demo isolation."""
from types import SimpleNamespace

import pytest
from filament_kit import demo, inventory_backends as backends
from filament_kit.core import plugins
from filament_kit.inventory_port import inventory_provider
from filament_kit.spoolman import Spoolman, SpoolmanError


def test_default_and_unknown():
    cfg = {"spoolman_url": "http://inventory"}
    assert type(backends.configured_client(cfg)) is Spoolman
    with pytest.raises(ValueError):
        backends.configured_client({**cfg, "inventory_backend": None})


def test_selected_transport(monkeypatch):
    calls = []

    def factory(url, timeout):
        assert (url, timeout) == ("http://inventory", 3)
        return lambda method, path, body: calls.append((method, path, body)) or {"id": 1}

    spec = backends.InventoryBackend("extra.transport", factory)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (
        SimpleNamespace(meta=SimpleNamespace(name="extra"), inventory_backends=(spec,)),))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": spec.key}
    backends.validate_selection(cfg)
    client = backends.configured_client(cfg, timeout=3)
    assert inventory_provider(client).get_spool(1) == {"id": 1}
    assert calls == [("GET", "spool/1", None)]
    assert client.base_url == cfg["spoolman_url"]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    monkeypatch.setattr(client, "_demo", lambda *args: {"demo": True})
    assert client.get("spool") == {"demo": True}
    assert len(calls) == 1


def test_disabled_backend_never_falls_back(monkeypatch):
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: ())
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": "extra.transport"}
    with pytest.raises(ValueError):
        backends.validate_selection(cfg)
    with pytest.raises(ValueError):
        backends.configured_client(cfg)


def test_report_queries_the_selected_inventory_service(monkeypatch):
    from filament_kit import report, updates

    version = {"version": "2.1.0"}
    spec = backends.InventoryBackend("extra.transport", lambda url, timeout: lambda *args: version)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (
        SimpleNamespace(meta=SimpleNamespace(name="extra"), inventory_backends=(spec,)),))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(updates, "version_text", lambda: "")
    cfg = {"spoolman_url": "http://inventory", "inventory_backend": spec.key}
    assert "Inventory service: 2.1.0" in report._versions_section(cfg)
    version["version"] = "2.1.0 private metadata"
    assert "private metadata" not in str(report._versions_section(cfg))


def test_transport_errors_are_sanitized(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def broken(*args):
        raise RuntimeError("private credential")

    client = backends.CompatibleClient("http://inventory", 2, broken)
    with pytest.raises(SpoolmanError, match="^spoolman_unreachable$"):
        client.get("spool")


def test_builtin_cannot_be_replaced():
    with pytest.raises(ValueError):
        backends.build_registry((backends.InventoryBackend("spoolman", lambda *args: None),))


def test_compatible_csv_transport_does_not_connect_in_demo(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    calls = []
    client = backends.CompatibleClient("http://inventory", 2, lambda *a: None,
                                       lambda url, timeout, kind: calls.append((url, timeout, kind)) or b"id,name")
    assert client.export_csv("spools") == b"id,name"
    assert calls == [("http://inventory", 2, "spools")]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    with pytest.raises(SpoolmanError):
        client.export_csv("spools")
    assert len(calls) == 1
