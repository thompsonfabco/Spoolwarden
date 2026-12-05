"""Explicit inventory transport selection with the existing Spoolman authority.

A trusted built-in module may contribute a compatible transport factory. The
configured endpoint remains authoritative, including for Moonraker and CSV
clients that still use its HTTP API directly. This is not a native-database
switch or a migration mechanism. Factories must honor the same endpoint,
timeouts, errors, operations and privilege boundaries as the default client.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable

from .core.registry import ContributionRegistry
from .spoolman import Spoolman, SpoolmanError

Request = Callable[[str, str, Any], Any]
Factory = Callable[[str, float], Request]
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class InventoryBackend:
    key: str  # stable module-owned transport identifier
    factory: Factory  # receives only endpoint and timeout, not the Hub config


def build_registry(specs: tuple[InventoryBackend, ...] = ()) -> ContributionRegistry[InventoryBackend]:
    result: ContributionRegistry[InventoryBackend] = ContributionRegistry()
    for spec in specs:
        if (type(spec) is not InventoryBackend or not isinstance(spec.key, str)
                or not _KEY.fullmatch(spec.key) or spec.key == "spoolman"
                or not callable(spec.factory)):
            raise ValueError("invalid inventory backend")
        result.register(spec.key, spec)
    result.seal()
    return result


def _selected(cfg: dict) -> str:
    name = cfg.get("inventory_backend", "spoolman")
    if not isinstance(name, str) or not _KEY.fullmatch(name):
        raise ValueError("invalid inventory_backend")
    return name


def _registry(cfg: dict) -> ContributionRegistry[InventoryBackend]:
    from .core.plugins import enabled_trusted_plugins

    specs = []
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.inventory_backends:
            if type(spec) is not InventoryBackend or not spec.key.startswith(f"{plugin.meta.name}."):
                raise ValueError("inventory backend must be owned by its module")
            specs.append(spec)
    return build_registry(tuple(specs))


def validate_selection(cfg: dict) -> None:
    """Validate configuration without constructing a transport or connecting."""
    name = _selected(cfg)
    if name != "spoolman" and name not in _registry(cfg).keys():
        raise ValueError("inventory backend is not installed and enabled")


class CompatibleClient(Spoolman):
    """Preserve the existing raw and semantic client behavior around a transport."""

    def __init__(self, url: str, timeout: float, request: Request):
        super().__init__(url, timeout)
        self._transport = request  # never receives the Hub config or authorization tokens

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        from . import demo

        if demo.is_on():
            return self._demo(method, path, body)
        try:
            return self._transport(method, path, body)
        except SpoolmanError:
            raise
        except Exception:
            # A transport exception may carry credentials; expose only the stable error.
            raise SpoolmanError("spoolman_unreachable", status=None) from None


def configured_client(cfg: dict, *, timeout: float | None = None, default=Spoolman):
    """Resolve one client per caller; never silently fall back to another backend.

    The default constructor parameter preserves existing explicit test and service
    injections. Backend changes require a coordinated restart of inventory users.
    """
    name = _selected(cfg)
    url = cfg["spoolman_url"]
    if name == "spoolman":
        return default(url) if timeout is None else default(url, timeout=timeout)
    registry = _registry(cfg)
    if name not in registry.keys():
        raise ValueError("inventory backend is not installed and enabled")
    deadline = 15 if timeout is None else timeout
    from . import demo

    # Construct lazily: even a trusted factory must never run as a
    # consequence of a demo inventory request. A later real request may
    # initialize it after demo is explicitly ended.
    factory = registry.get(name).factory
    import threading

    lock = threading.Lock()
    transport = None

    def request(method, path, body):
        nonlocal transport
        with lock:
            if transport is None:
                candidate = factory(url, deadline)
                if not callable(candidate):
                    raise TypeError("inventory backend factory must return a request callable")
                transport = candidate
        return transport(method, path, body)

    return CompatibleClient(url, deadline, request)
