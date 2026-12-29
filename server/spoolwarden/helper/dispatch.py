"""Unified `OpSpec` registry compiling `_SCHEMAS`, `OPS`, `_ACCESS_RULES`, and `_AUDIT_EVENTS`."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from spoolwarden.core.plugins import AccessRule, OpSpec

from . import (
    ops_backup,
    ops_certs,
    ops_datastore,
    ops_enterprise_auth,
    ops_enterprise_policy,
    ops_enterprise_secrets,
    ops_printers,
    ops_storage,
    ops_system,
)
from .access import _access

# Operation definitions used to compile the helper's protocol and access tables.
_ALL_SPECS: tuple[OpSpec, ...] = (
    *ops_system.OP_SPECS,
    *ops_storage.OP_SPECS,
    *ops_printers.OP_SPECS,
    *ops_backup.OP_SPECS,
    *ops_certs.OP_SPECS,
    *ops_datastore.OP_SPECS,
    *ops_enterprise_secrets.OP_SPECS,
    *ops_enterprise_policy.OP_SPECS,
    *ops_enterprise_auth.OP_SPECS,
)

OP_REGISTRY: dict[str, OpSpec] = {spec.name: spec for spec in _ALL_SPECS}
OPS: dict[str, Callable[..., Any]] = {name: spec.handler for name, spec in OP_REGISTRY.items()}
_SCHEMAS: dict[str, dict[str, Any]] = {name: spec.schema for name, spec in OP_REGISTRY.items()}
_ACCESS_RULES: dict[str, AccessRule] = {name: spec.access for name, spec in OP_REGISTRY.items()}
_AUDIT_EVENTS: dict[str, str] = {name: spec.audit_event for name, spec in OP_REGISTRY.items() if spec.audit_event}

LOCKED_OPS = (
    "module", "setting", "general", "general_group", "spoolman_url",
    "mode", "backup_keep", "apply", "job", "reader_usb", "port_change", "klipper_listener",
    "print_drain_end", "setup_code_use",
)
# Operations with their own checks that do not take a setup code.
NO_CODE_OPS = (
    "datastore_copy_epoch",
    "datastore_mark_stale",
    "trust_status",
    "backup_last",
    "enterprise_factor_begin",
    "enterprise_factor_verify",
    "enterprise_session_create_local",
    "enterprise_pkce_exchange",
    "enterprise_change_password",
    "enterprise_scim_op",
    "enterprise_approver_check",
    "enterprise_sso_status",
    "enterprise_admin_sign_in_check",
    "acme_csr",
    "acme_install",
)
BASE_NO_CODE_OPS = ("trust_status", "backup_last")

__all__ = [
    "BASE_NO_CODE_OPS",
    "LOCKED_OPS",
    "NO_CODE_OPS",
    "OPS",
    "OP_REGISTRY",
    "_ACCESS_RULES",
    "_AUDIT_EVENTS",
    "_SCHEMAS",
    "_access",
]
