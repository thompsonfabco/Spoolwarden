"""Spoolwarden Enterprise package: policy, RBAC, users, sessions, certificates, LDAP, SAML, OIDC, MFA, SIEM, SCIM, ACME, and service accounts.

Invariant 12: importing this package MUST NOT eagerly import the PostgreSQL driver or open any database handle.
All PostgreSQL access lives lazily inside `enterprise.store` and is only reached when Enterprise is enabled.
"""
from __future__ import annotations

from .. import config, modules
from . import (
    acme_client,
    certs,
    ldap_auth,
    mfa,
    oidc_auth,
    policy,
    rbac,
    saml_auth,
    scim,
    secrets_store,
    service_accounts,
    sessions,
    siem,
    users,
)

try:
    from . import scheduler
except ImportError:  # pragma: no cover - optional during staged remediation
    scheduler = None  # type: ignore[assignment]

__all__ = [
    "acme_client",
    "certs",
    "ldap_auth",
    "mfa",
    "oidc_auth",
    "policy",
    "rbac",
    "saml_auth",
    "scheduler",
    "scim",
    "secrets_store",
    "service_accounts",
    "sessions",
    "siem",
    "users",
    "is_enabled",
    "auth_enabled",
]


def is_enabled(cfg: dict | None = None) -> bool:
    """Return True when the `enterprise` module is enabled in configuration."""
    return "enterprise" in modules.enabled(cfg or config.load())


def auth_enabled(cfg: dict | None = None, *, on: bool | None = None) -> bool:
    """Whether a sign-in or authorization gate applies Enterprise rules (plan 4.6): always when the database mode
    forces them (datastore_mode.enterprise_auth_forced: ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED, and LEGACY_SPLIT
    with the settings lost), otherwise the module flag as today. `on`: a flag the caller already read (the startup
    snapshot), used instead of reading the settings again. Read per request."""
    from .. import datastore_mode
    if datastore_mode.enterprise_auth_forced():
        return True
    if on is not None:
        return bool(on)
    return is_enabled() if cfg is None else is_enabled(cfg)   # no argument when none is given (tests stand it in)
