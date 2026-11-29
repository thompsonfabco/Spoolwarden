"""Built-in Enterprise authentication providers and shared provider helpers."""
from __future__ import annotations

import contextvars
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .. import registry
from ..types import AuthenticatorProvider, CredentialMeta

_IN_HELPER_CTX: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "fk_ent_provider_in_helper",
    default=None,
)


@contextmanager
def helper_execution(enabled: bool = True) -> Iterator[None]:
    """Explicitly mark execution as running inside (or outside) the root helper process."""
    token = _IN_HELPER_CTX.set(bool(enabled))
    try:
        yield
    finally:
        _IN_HELPER_CTX.reset(token)


def _called_from_setup_helper() -> bool:
    """Return True when the active call stack originates inside `filament_kit.setup_helper`."""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return False
    depth = 0
    while frame is not None and depth < 40:
        mod = frame.f_globals.get("__name__", "")
        if mod == "filament_kit.setup_helper" or mod.endswith(".setup_helper"):
            return True
        frame = frame.f_back
        depth += 1
    return False


def in_helper_context(hint: dict[str, Any] | None = None) -> bool:
    """True when a local provider should execute directly against helper PG repositories instead of `helper_client`."""
    explicit = _IN_HELPER_CTX.get()
    if explicit is not None:
        return explicit
    if isinstance(hint, dict):
        if hint.get("_helper_tx") is not None:
            return True
        if "_in_helper" in hint:
            return bool(hint["_in_helper"])
    if os.environ.get("FK_PROCESS") == "helper" or os.environ.get("SPOOLWARDEN_PROCESS") == "helper":
        return True
    return _called_from_setup_helper()


def parse_utc_datetime(raw: Any) -> datetime | None:
    """Parse an ISO-8601 string, epoch timestamp, or datetime into a UTC-aware datetime (or None)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError(f"Unsupported datetime value: {raw!r}")


def parse_credential_meta(raw: Any) -> CredentialMeta:
    """Convert a helper JSON credential dict or `CredentialMeta` instance into `CredentialMeta`."""
    if isinstance(raw, CredentialMeta):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("Expected credential metadata dict")
    now = datetime.now(timezone.utc)
    return CredentialMeta(
        id=str(raw["id"]),
        user_id=str(raw["user_id"]),
        type=str(raw["type"]),
        state=raw.get("state", "active"),
        name=str(raw.get("name") or ""),
        created_at=parse_utc_datetime(raw.get("created_at")) or now,
        changed_at=parse_utc_datetime(raw.get("changed_at")) or now,
        last_used_at=parse_utc_datetime(raw.get("last_used_at")),
        expires_at=parse_utc_datetime(raw.get("expires_at")),
    )


from .ldap import LdapProvider  # noqa: E402
from .oidc import OidcProvider  # noqa: E402
from .password import PasswordProvider  # noqa: E402
from .recovery import RecoveryProvider  # noqa: E402
from .saml import SamlProvider  # noqa: E402
from .totp import TotpProvider  # noqa: E402

BUILTIN_PROVIDERS: tuple[AuthenticatorProvider, ...] = (
    PasswordProvider(),
    TotpProvider(),
    RecoveryProvider(),
    LdapProvider(),
    SamlProvider(),
    OidcProvider(),
)


def register_builtins() -> tuple[AuthenticatorProvider, ...]:
    """Idempotently register all 6 built-in providers in `enterprise.auth.registry`."""
    for provider in BUILTIN_PROVIDERS:
        try:
            registry.get(provider.id)
        except KeyError:
            registry.register(provider)
    return BUILTIN_PROVIDERS


register_builtins()

__all__ = [
    "BUILTIN_PROVIDERS",
    "LdapProvider",
    "OidcProvider",
    "PasswordProvider",
    "RecoveryProvider",
    "SamlProvider",
    "TotpProvider",
    "helper_execution",
    "in_helper_context",
    "parse_credential_meta",
    "parse_utc_datetime",
    "register_builtins",
]
