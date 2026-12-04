"""Filament-system adapters keyed by the adapter name in klipper_hardware.xml."""
from __future__ import annotations

from filament_kit.core.registry import ContributionRegistry

from .afc import Afc
from .base import Adapter
from .happyhare import HappyHare
from .lanedata import LaneData
from .single import Single
from .toolchanger import Toolchanger


def build_registry(
    extra: tuple[Adapter, ...] = (),
) -> ContributionRegistry[Adapter]:
    """Build a sealed registry; extra adapters must be trusted startup inputs."""
    registry: ContributionRegistry[Adapter] = ContributionRegistry()
    for adapter in (Single(), Toolchanger(), Afc(), HappyHare(), LaneData(), *extra):
        if not isinstance(adapter, Adapter):
            raise TypeError("expected a filament-system Adapter")
        registry.register(adapter.name, adapter)
    registry.seal()
    return registry


_ADAPTERS = build_registry()


def get(name: str) -> Adapter:
    return _ADAPTERS.get(name)
