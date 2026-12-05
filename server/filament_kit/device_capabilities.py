"""Advisory device capabilities, separate from pairing scopes and permissions.

A trusted module may contribute CapabilitySpec records through HubPlugin.
Call pairing.devices(include_capabilities=True) to obtain capability hints.
Never use these hints for authorization, device attestation or command routing:
a reported client kind is not authenticated proof of the hardware attached.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .core.registry import ContributionRegistry


@dataclass(frozen=True)
class CapabilitySpec:
    """One capability and the paired device metadata it matches."""

    key: str  # stable machine-readable capability identifier
    types: tuple[str, ...] = ()  # existing pairing-derived device types
    kinds: tuple[str, ...] = ()  # advisory client-reported kinds


def build_registry(extra: tuple[CapabilitySpec, ...] = ()) -> ContributionRegistry[CapabilitySpec]:
    registry: ContributionRegistry[CapabilitySpec] = ContributionRegistry()
    for spec in (
        CapabilitySpec("weight_measurement", types=("station",)),
        CapabilitySpec("nfc_intake", types=("station",)),
        CapabilitySpec("preset_sync", kinds=("pc",)),
        *extra,
    ):
        if (type(spec) is not CapabilitySpec
                or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", spec.key)
                or not (spec.types or spec.kinds)
                or any(not isinstance(x, str) or not x for x in (*spec.types, *spec.kinds))):
            raise ValueError("invalid device capability declaration")
        registry.register(spec.key, spec)
    registry.seal()
    return registry


def configured_registry() -> ContributionRegistry[CapabilitySpec]:
    from .core.plugins import enabled_trusted_plugins

    return build_registry(tuple(spec for plugin in enabled_trusted_plugins()
                                for spec in plugin.device_capabilities))


def for_device(device: dict, registry: ContributionRegistry[CapabilitySpec]) -> tuple[str, ...]:
    """Return descriptive matches without mutating the device or its credentials."""
    return tuple(spec.key for spec in registry.values()
                 if device.get("type") in spec.types or device.get("kind") in spec.kinds)
