"""Thread-safe registry for pluggable authentication factor providers."""
from __future__ import annotations

import threading
from typing import Any

from .types import AccountRef, AuthenticatorProvider, ClientContext, FactorRole

_LOCK = threading.RLock()
_PROVIDERS: dict[str, AuthenticatorProvider] = {}
_BUILTINS_LOADED = False


def register(provider: AuthenticatorProvider) -> None:
    """Register an AuthenticatorProvider by its unique id."""
    if not isinstance(provider, AuthenticatorProvider):
        raise TypeError(f"Expected AuthenticatorProvider, got {type(provider).__name__}")
    pid = str(getattr(provider, "id", "") or "").strip()
    if not pid:
        raise ValueError("Provider id must be a non-empty string")
    with _LOCK:
        _PROVIDERS[pid] = provider


def unregister(provider_id: str) -> None:
    """Remove a registered provider by id if present."""
    with _LOCK:
        _PROVIDERS.pop(str(provider_id), None)


def ensure_builtins_loaded() -> None:
    """Lazily import built-in providers once on first lookup."""
    global _BUILTINS_LOADED
    with _LOCK:
        if _BUILTINS_LOADED:
            return
        _BUILTINS_LOADED = True
    try:
        from . import providers as _providers  # noqa: F401

        register_fn = getattr(_providers, "register_builtins", None)
        if callable(register_fn):
            register_fn()
    except ImportError:
        pass


def get(provider_id: str) -> AuthenticatorProvider:
    """Look up a registered provider by id; raises KeyError if unknown."""
    ensure_builtins_loaded()
    pid = str(provider_id)
    with _LOCK:
        try:
            return _PROVIDERS[pid]
        except KeyError:
            raise KeyError(f"Unknown authentication provider: {pid!r}") from None


def all_providers() -> tuple[AuthenticatorProvider, ...]:
    """Return all currently registered providers in registration order."""
    ensure_builtins_loaded()
    with _LOCK:
        return tuple(_PROVIDERS.values())


def available(
    account: AccountRef | None,
    policy: dict[str, Any],
    client: ClientContext,
    *,
    role: FactorRole | None = None,
) -> tuple[AuthenticatorProvider, ...]:
    """Return registered providers applicable to the given account, policy, client, and optional role."""
    snapshot = all_providers()
    out: list[AuthenticatorProvider] = []
    for provider in snapshot:
        if role is not None and role not in provider.roles:
            continue
        if provider.applicable(account, policy, client):
            out.append(provider)
    return tuple(out)


def first_factors(policy: dict[str, Any], client: ClientContext) -> tuple[AuthenticatorProvider, ...]:
    """The first factors the policy enables, for any caller: the one list an anonymous factor list and the public
    `/api/info` methods both come from. It never depends on an account, so a username changes nothing."""
    return available(None, policy, client, role="first")


def sign_in_method(provider: AuthenticatorProvider) -> str:
    """The method name a provider goes by in `/api/info` and in auth events (`local`, `ldap`, `saml`, `oidc`,
    `totp`, `recovery`): a helper-verified first factor signs in a local account, as a session's `auth_method`
    records it; any other provider is its id."""
    if "first" in provider.roles and getattr(provider, "verifier", "") == "helper":
        return "local"
    return str(provider.id)


def reset_for_tests(*, mark_loaded: bool = False) -> None:
    """Reset registry state for unit tests."""
    global _BUILTINS_LOADED
    with _LOCK:
        _PROVIDERS.clear()
        _BUILTINS_LOADED = bool(mark_loaded)
