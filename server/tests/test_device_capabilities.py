"""Capability metadata is additive and does not alter paired-device authority."""
from types import SimpleNamespace

import pytest

from spoolwarden import device_capabilities as caps
from spoolwarden.core import plugins


def test_station_and_unknown_device():
    registry = caps.build_registry()
    assert caps.for_device({"type": "station"}, registry) == ("weight_measurement", "nfc_intake")
    assert caps.for_device({"kind": "station"}, registry) == ()
    assert caps.for_device({"kind": "unrecognized"}, registry) == ()


def test_enabled_module_capability(monkeypatch):
    spec = caps.CapabilitySpec("environment.humidity", kinds=("sensor",))
    monkeypatch.setattr(plugins, "enabled_trusted_plugins",
                        lambda: (SimpleNamespace(device_capabilities=(spec,)),))
    device = {"kind": "sensor", "role": "viewer"}
    assert caps.for_device(device, caps.configured_registry()) == ("environment.humidity",)
    assert device == {"kind": "sensor", "role": "viewer"}


def test_duplicate_capability_rejected():
    with pytest.raises(ValueError):
        caps.build_registry((caps.CapabilitySpec("weight_measurement", kinds=("pc",)),))
