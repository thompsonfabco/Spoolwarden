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
    "sign_in_gate",
]


def is_enabled(cfg: dict | None = None) -> bool:
    """Return True when the `enterprise` module is enabled in configuration."""
    return "enterprise" in modules.enabled(cfg or config.load_bootstrap())


def auth_enabled(cfg: dict | None = None, *, on: bool | None = None) -> bool:
    """Whether a sign-in or authorization gate applies Enterprise rules: always when the database mode
    forces them (datastore_mode.enterprise_auth_forced: ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED, and LEGACY_SPLIT
    with the settings lost), otherwise the module flag as today. `on`: a flag the caller already read (the startup
    snapshot), used instead of reading the settings again. Read per request."""
    from .. import datastore_mode
    if datastore_mode.enterprise_auth_forced():
        return True
    if on is not None:
        return bool(on)
    return is_enabled() if cfg is None else is_enabled(cfg)   # no argument when none is given (tests stand it in)


def sign_in_gate(load) -> tuple[bool, Exception | None]:
    """For a sign-in gate: whether Enterprise rules apply, and the refusal for damaged settings (None when they read). Where
    the database mode forces sign-in, damaged settings do not stop the gate: it reads the database policy first, and
    raises the refusal for whoever passes. `load` returns the settings. A mode that is not healthy is refused here."""
    from .. import datastore_mode
    try:
        cfg = datastore_mode.read_settings(load)
    except datastore_mode.DatastoreRefused as exc:
        if not datastore_mode.read_mode().ok:
            raise
        return True, exc
    return auth_enabled(on="enterprise" in modules.enabled(cfg)), None
