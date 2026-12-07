"""Registry mapping canonical profile_id strings to declarative specs and adapter classes."""
from __future__ import annotations

from .base import ProfileSpec, ProtocolAdapter, ProtocolError
from .cura import CURA_SPEC, CuraAdapter
from .moonraker import MOONRAKER_SPEC, MoonrakerAdapter
from .orca_agent_api import ORCA_AGENT_SPEC, OrcaAgentAdapter
from .print_host import PRINT_HOST_SPEC, PrintHostAdapter
from .prusalink import PRUSALINK_SPEC, PrusaLinkAdapter

_ADAPTER_REGISTRY: dict[str, tuple[ProfileSpec, type[ProtocolAdapter]]] = {
    "orca-host": (PRINT_HOST_SPEC, PrintHostAdapter),
    "prusa-octo": (PRINT_HOST_SPEC, PrintHostAdapter),
    "cura-octo": (CURA_SPEC, CuraAdapter),
    "orca-moonraker": (MOONRAKER_SPEC, MoonrakerAdapter),
    "prusa-link": (PRUSALINK_SPEC, PrusaLinkAdapter),
    "orca-sw-agent": (ORCA_AGENT_SPEC, OrcaAgentAdapter),
}  # Supported Stage 3 protocol adapter registry.


def get_adapter(profile_id: str, **kwargs) -> ProtocolAdapter:
    """Instantiate the protocol adapter for profile_id or raise ProtocolError(404)."""
    entry = _ADAPTER_REGISTRY.get(profile_id)
    if entry is None:
        raise ProtocolError(404, "unsupported_profile", f"unsupported native profile: {profile_id}")
    _, cls = entry
    if cls is PrintHostAdapter:
        return cls(profile_id=profile_id, **kwargs)
    return cls(**kwargs)


def list_supported_profiles() -> tuple[str, ...]:
    """Return sorted profile_id strings with registered adapters."""
    return tuple(sorted(_ADAPTER_REGISTRY))
