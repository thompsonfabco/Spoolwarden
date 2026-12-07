"""Scoped companion and native-gateway identity and authentication helpers."""
from __future__ import annotations

from .auth import PrincipalProof, proof, resolve_companion_actor, scoped_tx, scoped_write_tx
from .identity import (
    ALLOWED_OPERATIONS,
    CLIENT_KINDS,
    FORBIDDEN_OPERATIONS,
    RateLimiter,
    enroll_gateway_client,
    gateway_client_command,
    list_gateway_clients,
    revoke_gateway_client,
    validate_binding_spec,
)

__all__ = [
    "ALLOWED_OPERATIONS",
    "CLIENT_KINDS",
    "FORBIDDEN_OPERATIONS",
    "PrincipalProof",
    "RateLimiter",
    "enroll_gateway_client",
    "gateway_client_command",
    "list_gateway_clients",
    "proof",
    "resolve_companion_actor",
    "revoke_gateway_client",
    "scoped_tx",
    "scoped_write_tx",
    "validate_binding_spec",
]
