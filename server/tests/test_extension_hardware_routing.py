"""Contributed printer and hardware contracts fail closed at domain boundaries."""
from types import SimpleNamespace

import pytest
from spoolwarden import demo, hardware_readers
from spoolwarden.bridge import family, onboarding, registry, camera
from spoolwarden.core import plugins
from spoolwarden.telemetry import MetricSpec


def test_discovery_returns_only_public_fields(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    provider = SimpleNamespace(discover=lambda: [onboarding.Candidate("p1", "Printer", "Model")])
    printers = family.Printers(providers={"extra": provider})
    assert onboarding.discover(printers, "extra") == [
        {"id": "p1", "name": "Printer", "model": "Model", "family": "extra"}]
    with pytest.raises(family.NotSupported):
        onboarding.onboard(printers, "extra", "p1")


def test_onboarding_rejects_cross_family(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    provider = SimpleNamespace(onboard=lambda candidate: registry.Printer("p1", family="bambu"))
    printers = family.Printers(providers={"extra": provider})
    with pytest.raises(ValueError):
        onboarding.onboard(printers, "extra", "p1")


def test_camera_unknown_family_never_uses_bambu_source(monkeypatch, tmp_path):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    p = registry.Printer("p1", family="extra", configured=True, model="X1C", ip="example", access_code="12345678")
    hub = camera.Hub(lookup=lambda serial: p, runtime_dir=tmp_path)
    with pytest.raises(camera.NoCamera):
        hub.check("p1")


def test_hardware_reader_owner_and_demo(monkeypatch):
    spec = MetricSpec("extra.rh", "%", 0, 100)
    reader = hardware_readers.HardwareReader("extra.reader", spec.key, lambda: [("sensor1", 30)])
    plugin = SimpleNamespace(meta=SimpleNamespace(name="extra"), telemetry_metrics=(spec,), hardware_readers=(reader,))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (plugin,))
    reg = hardware_readers.configured_registry({})
    got = []
    history = SimpleNamespace(record_many=lambda rows, **kw: got.extend(rows) or len(rows))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    assert hardware_readers.poll(reg, history) == 1
    assert got == [("extra.rh", "sensor1", 30)]
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert hardware_readers.poll(reg, history) == 0
    assert len(got) == 1
