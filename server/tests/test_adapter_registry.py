"""Filament adapters can be assembled without changing lookup logic."""
import pytest

from spoolwarden.bridge.klipper import adapters
from spoolwarden.bridge.klipper.adapters.base import Adapter


class ExtraAdapter(Adapter):
    name = "test-extra"


def test_extra_adapter_is_registered_in_isolated_registry():
    extra = ExtraAdapter()
    registry = adapters.build_registry((extra,))
    assert registry.get(extra.name) is extra
    assert registry.get("single").name == "single"
    assert registry.is_sealed
    with pytest.raises(KeyError):
        adapters.get(extra.name)


def test_builtin_name_cannot_be_replaced():
    class Duplicate(Adapter):
        name = "single"

    with pytest.raises(ValueError):
        adapters.build_registry((Duplicate(),))


def test_non_adapter_rejected():
    with pytest.raises(TypeError):
        adapters.build_registry((object(),))
