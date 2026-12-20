"""Thread-safe registry for pluggable authentication factor providers."""
from __future__ import annotations

import threading
from typing import Any

from .types import AccountRef, AuthenticatorProvider, ClientContext, FactorRole

_LOCK = threading.RLock()
_PROVIDERS: dict[str, AuthenticatorProvider] = {}
_BUILTINS_LOADED = False  # the built-in load has started (it may still run: see _BUILTINS_DONE)
_BUILTINS_DONE = threading.Event()  # set once the built-in providers are registered (or their import failed)
_BUILTINS_LOADER: int | None = None  # the thread that is registering the built-in providers, while it does


def _provider_id(provider: AuthenticatorProvider) -> str:
    if not isinstance(provider, AuthenticatorProvider):
        raise TypeError(f"Expected AuthenticatorProvider, got {type(provider).__name__}")
    pid = str(getattr(provider, "id", "") or "").strip()
    if not pid:
        raise ValueError("Provider id must be a non-empty string")
    return pid


def register(provider: AuthenticatorProvider) -> None:
    """Register an AuthenticatorProvider by its unique id. ValueError when another provider has that id: the first one
    stays, or a later one could take over its sign-ins. Registering the same provider again changes nothing."""
    pid = _provider_id(provider)
    with _LOCK:
        if _PROVIDERS.setdefault(pid, provider) is not provider:
            raise ValueError(f"An authentication provider with the id {pid!r} is already registered")


def register_if_absent(provider: AuthenticatorProvider) -> None:
    """Register a provider unless one with its id is already in; never waits for the built-in load (the built-in
    registration itself calls it, possibly while another thread waits for that load)."""
    pid = _provider_id(provider)
    with _LOCK:
        _PROVIDERS.setdefault(pid, provider)


def unregister(provider_id: str) -> None:
    """Remove a registered provider by id if present."""
    with _LOCK:
        _PROVIDERS.pop(str(provider_id), None)


def ensure_builtins_loaded() -> None:
    """Lazily import built-in providers once on first lookup. Another thread that looks up while the first one is
    still registering them waits until they are all in; the registering thread's own lookups do not wait."""
    global _BUILTINS_LOADED, _BUILTINS_LOADER
    me = threading.get_ident()
    with _LOCK:
        if _BUILTINS_LOADED:
            if _BUILTINS_DONE.is_set() or _BUILTINS_LOADER == me:
                return
            loader = False
        else:
            _BUILTINS_LOADED, _BUILTINS_LOADER, loader = True, me, True
    if not loader:
        _BUILTINS_DONE.wait()
        return
    try:
        from . import providers as _providers  # noqa: F401

        register_fn = getattr(_providers, "register_builtins", None)
        if callable(register_fn):
            register_fn()
    except ImportError:
        pass
    finally:
        with _LOCK:
            _BUILTINS_LOADER = None
        _BUILTINS_DONE.set()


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
    global _BUILTINS_LOADED, _BUILTINS_LOADER
    with _LOCK:
        _PROVIDERS.clear()
        _BUILTINS_LOADED = bool(mark_loaded)
        _BUILTINS_LOADER = None
        if mark_loaded:
            _BUILTINS_DONE.set()
        else:
            _BUILTINS_DONE.clear()
