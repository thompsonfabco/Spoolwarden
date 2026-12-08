"""Shared contribution registry contracts."""
import pytest

from spoolwarden.core.registry import ContributionRegistry


def test_order_and_duplicate_rejection():
    registry = ContributionRegistry()
    registry.register("first", 1)
    registry.register("second", 2)
    with pytest.raises(ValueError):
        registry.register("first", 3)
    assert registry.keys() == ("first", "second")
    assert registry.values() == (1, 2)
    assert registry.get("first") == 1


@pytest.mark.parametrize("key", ["", " ", " padded", None, 1])
def test_invalid_keys(key):
    registry = ContributionRegistry()
    with pytest.raises(ValueError):
        registry.register(key, object())


def test_sealed_registry_and_unknown_key():
    registry = ContributionRegistry()
    registry.register("first", 1)
    registry.seal()
    registry.seal()
    assert registry.is_sealed
    with pytest.raises(RuntimeError):
        registry.register("second", 2)
    with pytest.raises(KeyError):
        registry.get("missing")
    assert registry.values() == (1,)
