"""Standalone Orca Slicer PrinterAgentBase adapter for Spoolwarden."""
from __future__ import annotations

from .agent import (
    AGENT_ID,
    ERR_APPROVAL_HELD,
    ERR_OK,
    ERR_PERMISSION_DENIED,
    ERR_UNSUPPORTED_CONTROL,
    ERR_UNSUPPORTED_GCODE,
    SpoolwardenOrcaAgent,
    register_agent,
    validate_credential,
)
from .client import SpoolwardenHttpClient, WssStatusStream
from .status_map import clear_stale_state, map_gateway_status
from .tls import build_strict_ssl_context, validate_https_origin

__version__ = "0.1.0"  # package version for standalone agent distributable

__all__ = [
    "AGENT_ID",
    "ERR_APPROVAL_HELD",
    "ERR_OK",
    "ERR_PERMISSION_DENIED",
    "ERR_UNSUPPORTED_CONTROL",
    "ERR_UNSUPPORTED_GCODE",
    "SpoolwardenHttpClient",
    "SpoolwardenOrcaAgent",
    "WssStatusStream",
    "__version__",
    "build_strict_ssl_context",
    "clear_stale_state",
    "map_gateway_status",
    "register_agent",
    "validate_credential",
    "validate_https_origin",
]
