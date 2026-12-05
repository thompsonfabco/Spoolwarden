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
CsvExport = Callable[[str, float, str], bytes]
MAX_CSV_BYTES = 64 << 20
NATIVE_URL = "http://127.0.0.1:7913"
NATIVE_UNIT = "filament-kit-inventory.service"
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class InventoryBackend:
    key: str  # stable module-owned transport identifier
    factory: Factory  # receives only endpoint and timeout, not the Hub config
    csv_export: CsvExport | None = None  # optional same-authority CSV transport


def build_registry(specs: tuple[InventoryBackend, ...] = ()) -> ContributionRegistry[InventoryBackend]:
    result: ContributionRegistry[InventoryBackend] = ContributionRegistry()
    for spec in specs:
        if (type(spec) is not InventoryBackend or not isinstance(spec.key, str)
                or not _KEY.fullmatch(spec.key) or spec.key in ("spoolman", "native")
                or not callable(spec.factory)
                or (spec.csv_export is not None and not callable(spec.csv_export))):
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
    if name == "native":
        if cfg.get("spoolman_url") != NATIVE_URL:
            raise ValueError(f"native inventory requires spoolman_url {NATIVE_URL}")
        return
    if name != "spoolman" and name not in _registry(cfg).keys():
        raise ValueError("inventory backend is not installed and enabled")


class CompatibleClient(Spoolman):
    """Preserve the existing raw and semantic client behavior around a transport."""

    def __init__(self, url: str, timeout: float, request: Request, csv_export: CsvExport | None = None):
        super().__init__(url, timeout)
        self._transport = request  # never receives the Hub config or authorization tokens
        self._csv_export = csv_export

    def export_csv(self, kind: str) -> bytes | None:
        """Use a contributed export transport, or retain the authoritative endpoint."""
        from . import demo

        if kind not in ("spools", "filaments"):
            raise ValueError("unknown inventory export")
        if demo.is_on():
            raise SpoolmanError("inventory export unavailable in demo", status=409)
        if self._csv_export is None:
            return None
        try:
            data = self._csv_export(self.base_url, self.timeout, kind)
            if type(data) is not bytes or len(data) > MAX_CSV_BYTES:
                raise ValueError("invalid inventory export response")
            return data
        except SpoolmanError as exc:
            raise SpoolmanError("inventory export unavailable", status=exc.status) from None
        except Exception:
            raise SpoolmanError("spoolman_unreachable", status=None) from None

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


def configured_client(cfg: dict, *, timeout: float | None = None, default=Spoolman, hub_owned=True):
    """Resolve one client per caller; never silently fall back to another backend.

    The default constructor parameter preserves existing explicit test and service
    injections. Backend changes require a coordinated restart of inventory users.
    """
    name = _selected(cfg)
    url = cfg["spoolman_url"]
    if name in ("spoolman", "native"):
        if name == "native":
            validate_selection(cfg)
        client = default(url) if timeout is None else default(url, timeout=timeout)
        if hub_owned and isinstance(client, Spoolman):
            client.inventory_backend_key = name  # Bind semantic observations to the selected transport.
        return client
    registry = _registry(cfg)
    if name not in registry.keys():
        raise ValueError("inventory backend is not installed and enabled")
    deadline = 15 if timeout is None else timeout
    from . import demo

    # Construct lazily: even a trusted factory must never run as a
    # consequence of a demo inventory request. A later real request may
    # initialize it after demo is explicitly ended.
    backend = registry.get(name)
    factory = backend.factory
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

    client = CompatibleClient(url, deadline, request, backend.csv_export)
    if hub_owned:
        client.inventory_backend_key = name  # Preserve contributed authority identity on semantic reads.
    return client
