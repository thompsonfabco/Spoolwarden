"""Module-owned hardware polling, independent of advisory device capabilities.

A reader may collect only its own declared telemetry metric. A reader must
authenticate the physical source and enforce configured network policy before
returning measurements. Device claims or client-reported kinds are not proof.
No generic network endpoints or credentials are accepted by the poller.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Callable

from . import datastore_mode, demo
from .core.registry import ContributionRegistry

log = logging.getLogger(__name__)
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,95}")
MAX_READINGS = 100


@dataclass(frozen=True)
class HardwareReader:
    key: str  # module-owned polling operation
    metric: str  # declared metric owned by the same module
    read: Callable[[], list[tuple[str, float]]]  # verified source identifiers and values


def configured_registry(cfg):
    from .core.plugins import enabled_trusted_plugins

    registry: ContributionRegistry[HardwareReader] = ContributionRegistry()
    for plugin in enabled_trusted_plugins(cfg):
        owned = {spec.key for spec in plugin.telemetry_metrics}
        for reader in plugin.hardware_readers:
            if (type(reader) is not HardwareReader or not _KEY.fullmatch(reader.key)
                    or not reader.key.startswith(f"{plugin.meta.name}.")
                    or not isinstance(reader.metric, str)
                    or not reader.metric.startswith(f"{plugin.meta.name}.")
                    or reader.metric not in owned or not callable(reader.read)):
                raise ValueError("invalid hardware reader")
            registry.register(reader.key, reader)
    registry.seal()
    return registry


def poll(registry, history):
    """Poll trusted sources independently; never invoke a real reader in demo mode."""
    if history is None or demo.is_on():
        return 0
    count = 0
    blocked = None
    for reader in registry.values():
        try:
            readings = reader.read()
            if not isinstance(readings, (list, tuple)) or len(readings) > MAX_READINGS:
                raise ValueError("invalid hardware readings")
            count += history.record_many([(reader.metric, source, value) for source, value in readings], real_only=True)
        except Exception as exc:
            refused = datastore_mode.refusal_from(exc)
            if refused is not None:
                blocked = blocked or refused
                continue
            # Do not leak credentials, identifiers or native payloads from a failed reader.
            log.warning("hardware reader failed: %s", reader.key)
    if blocked is not None:
        raise blocked  # Let the loop report the pause after polling the other readers.
    return count
