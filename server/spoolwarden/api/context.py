"""Application dependency context for the Spoolwarden HTTP API.

Holds shared service instances, printer/bridge managers, and the sealed
``core.hooks.get_providers()`` ports (``auth``, ``authorization``, ``audit``)
so route handlers stay pure top-level functions without closing over
``create_app()`` locals.
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request

from .. import config, modules, storage
from ..bridge import camera, mapping
from ..bridge.connection import Manager
from ..core.hooks import AuditSink, AuthProvider, AuthorizationProvider, get_providers
from ..intake import ReadCap
from ..spoolman import Spoolman
from ..station_client import StationClient
from ..station_p4 import Sessions
from ..telemetry import configured_registry as telemetry_registry
from ..telemetry_history import TelemetryHistory
from ..hardware_readers import configured_registry as hardware_registry
from ..telemetry_ingress import StationIngress
from ..rule_journal import RuleJournal


@dataclass
class AppContext:
    """Shared dependencies and provider ports attached to ``app.state.ctx``."""

    sm: Any
    printers: Any
    camera_hub: Any
    mapper: Any
    claude: Any
    cfg: dict[str, Any]
    on: frozenset[str]
    setup: dict[str, Any] | None
    cap: ReadCap
    auth: AuthProvider
    authorization: AuthorizationProvider
    audit: AuditSink
    _station: list[Any] = field(default_factory=lambda: [None, None])
    telemetry: TelemetryHistory | None = None  # module-owned ingestion uses the shared history
    hardware_readers: Any = None  # sealed, enabled module polling registry
    station_ingress: StationIngress | None = None  # authenticated, opt-in station samples
    rule_journal: RuleJournal = field(default_factory=RuleJournal)
    p4_sessions: Sessions = field(default_factory=Sessions)

    def station_client(self) -> StationClient | None:
        """Return a cached ``StationClient`` for the configured station URL."""
        url = (config.load().get("station") or {}).get("url")
        if not url:
            return None
        if self._station[0] != url:
            self._station[:] = [url, StationClient(url)]
        return self._station[1]

    @staticmethod
    def rules() -> dict:
        """Return current storage rules (call from a worker thread)."""
        return storage.current()


def build_context(
    sm: Spoolman | None = None,
    *,
    claude: Any = None,
    printers: Any = None,
    camera_hub: Any = None,
    mapper: Any = None,
    enabled_modules: frozenset[str] | None = None,
    setup: dict[str, Any] | None = None,
) -> AppContext:
    """Construct an ``AppContext`` from explicit overrides, config, and ``core.hooks``."""
    cfg = config.load()
    storage.migrate_at_start()
    on = enabled_modules if enabled_modules is not None else modules.enabled(cfg)
    sm = sm if sm is not None else configured_client(cfg, default=Spoolman)
    if "printers" in on:
        printers = printers if printers is not None else Manager(spoolman=sm)
        camera_hub = camera_hub if camera_hub is not None else camera.Hub(printer_state=printers.state)
        mapper = mapper if mapper is not None else mapping.Mapper(printers)
    cap = ReadCap(config.paths().state / "reads.json", cfg["reads_per_day"])
    providers = get_providers()
    metrics = telemetry_registry({**cfg, "modules": {name: True for name in on}})
    history = TelemetryHistory(metrics) if metrics.keys() else None
    return AppContext(
        sm=sm,
        printers=printers,
        camera_hub=camera_hub,
        mapper=mapper,
        claude=claude,
        cfg=cfg,
        on=on,
        setup=setup,
        cap=cap,
        auth=providers.auth,
        authorization=providers.authorization,
        audit=providers.audit_sink,
        telemetry=history,
        station_ingress=StationIngress(history) if history is not None else None,
        hardware_readers=hardware_registry({**cfg, "modules": {name: True for name in on}}),
    )


def get_ctx(request: Request) -> AppContext:
    """Return the ``AppContext`` bound to the Starlette application."""
    return request.app.state.ctx
