"""Explicit inventory transport selection: the native inventory, or a contributed compatible transport.

A trusted built-in module may contribute a compatible transport factory. The
configured endpoint remains authoritative, including for Moonraker and CSV
clients that still use its HTTP API directly. This is not a migration
mechanism. Factories must honor the same endpoint, timeouts, errors,
operations and privilege boundaries as the default client.

Native is the only built-in backend. A config that still names Spoolman is a
fail-closed state (`fail_closed`): the 0.8 program cannot run Spoolman, and
`modules apply` refuses with `RECOVERY_LINE`.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import subprocess
from typing import Any, Callable

from .core.registry import ContributionRegistry
from .inventory_client import InventoryError, names_as_text, no_answer, refusal_text
from .release import REPO
from .spoolman import Spoolman, SpoolmanError

Request = Callable[[str, str, Any], Any]
Factory = Callable[[str, float], Request]
CsvExport = Callable[[str, float, str], bytes]
MAX_CSV_BYTES = 64 << 20
NATIVE_URL = "http://127.0.0.1:7913"
NATIVE_UNIT = "filament-kit-inventory.service"
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
# The one line printed when the settings still name Spoolman (plan 2.7, "Failure rule"): back to 0.7.7, then migrate again.
RECOVERY_LINE = (
    "This Hub has the 0.8 program, but its settings still name Spoolman. Go back to 0.7.7 with: "
    f"curl -fsSL https://github.com/{REPO}/releases/download/v0.7.7/get.sh | sudo bash -s -- --version 0.7.7 ; "
    "then run the update again with --migrate.")
REPAIR_LINE = "sudo spoolwarden modules apply"  # the one existing command that finishes the steps after the commit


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


def _explicit_spoolman(cfg: dict) -> bool:
    """The backend says `spoolman`, or the old `spoolman` feature is switched on."""
    mods = cfg.get("modules")
    return bool(isinstance(mods, dict) and mods.get("spoolman")) or cfg.get("inventory_backend") == "spoolman"


def _no_saved_settings(cfg: dict) -> bool:
    """True when no settings were saved: `cfg` is `{}`, or it is `config.load` merged (every default key present) and the
    file itself is empty. The saved file's own keys decide: a file holding only default values is a saved file."""
    from .config import DEFAULTS

    if not cfg:
        return True
    if not all(k in cfg for k in DEFAULTS) or any(k != "server_name" and DEFAULTS.get(k) != v for k, v in cfg.items()):
        return False
    from . import config, moved_store

    try:
        return not config.load_raw()
    except moved_store.Unreachable:
        raise                       # ENTERPRISE_PG: the database does not answer, which is not "no settings"
    except (OSError, ValueError):
        return True  # settings that cannot be read are no settings (the preflight reads them the same way)


def names_spoolman(cfg: dict, *, remote_counts: bool = True) -> bool:
    """The one rule for "these settings name Spoolman" (install/migrate_preflight.py keeps a pinned copy that must run
    without this package; `cfg` is the saved settings, raw or as `config.load` merges them). It counts: `inventory_backend`
    `spoolman`; the old `spoolman` feature on; no backend with the Hub feature on, whatever the address (a pre-modules
    file has the Hub on); `remote_counts` False leaves out the last case (a Weigh Station never reads the inventory).
    A new install (an empty file, or `native`) never names it: `modules.set_mode` writes `native`. No saved settings
    at all (an empty file, or what `config.load` gives for none: the defaults alone) is a new install too; a file that
    holds only default values is saved settings and names it."""
    if _explicit_spoolman(cfg):
        return True
    if not remote_counts or cfg.get("inventory_backend") is not None or _no_saved_settings(cfg):
        return False
    from .modules import enabled

    return "server" in enabled(cfg)


def _registry(cfg: dict) -> ContributionRegistry[InventoryBackend]:
    from .core.plugins import enabled_trusted_plugins

    specs = []
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.inventory_backends:
            if type(spec) is not InventoryBackend or not spec.key.startswith(f"{plugin.meta.name}."):
                raise ValueError("inventory backend must be owned by its module")
            specs.append(spec)
    return build_registry(tuple(specs))


def validate_selection(cfg: dict, *, remote_counts: bool = True) -> None:
    """Validate configuration without constructing a transport or connecting."""
    if names_spoolman(cfg, remote_counts=remote_counts):
        raise ValueError(RECOVERY_LINE)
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
        except Exception as exc:
            from . import datastore_mode

            refused = datastore_mode.refusal_from(exc)
            if refused is not None and refused.reason in datastore_mode.REASONS:
                # A contributed transport may include credentials in its detail, mode or action.
                mode = refused.mode if refused.mode in datastore_mode.MODES else datastore_mode.RECOVERY_REQUIRED
                action = datastore_mode.RECORD_ACTIONS.get(refused.reason)
                if refused.reason == "recovery_required" and refused.action == datastore_mode.HOME_PG_ACTION:
                    action = datastore_mode.HOME_PG_ACTION
                elif refused.reason == "migrating" and refused.action == datastore_mode.BUSY_ACTION:
                    action = datastore_mode.BUSY_ACTION
                raise datastore_mode.DatastoreRefused(refused.reason, mode=mode,
                                                      action=action if action == refused.action else None) from None
            if isinstance(exc, InventoryError):
                raise InventoryError("inventory export unavailable", status=exc.status) from None
            raise SpoolmanError("spoolman_unreachable", status=None) from None

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        from . import demo

        if demo.is_on():
            return names_as_text(self._demo(method, path, body))
        try:
            return names_as_text(self._transport(method, path, body))     # a number name reads as text, as the Hub's own client does
        except InventoryError as exc:
            if exc.status is None:
                raise no_answer(exc, unsure=exc.unsure, unsent=exc.unsent) from None
            # Its text is the transport's own and may repeat the upstream body.
            refused = InventoryError(refusal_text(method, path, exc.status), status=exc.status, body=exc.body,
                                    unsure=exc.unsure)
            refused.change = method != "GET"
            raise refused from None
        except Exception as exc:
            # A transport exception may carry credentials; expose only the stable error. A write that raised may have been
            # stored: its result is not known.
            raise no_answer(exc, unsure=method != "GET") from None


def configured_client(cfg: dict, *, timeout: float | None = None, default=Spoolman, hub_owned=True):
    """Resolve one client per caller; never silently fall back to another backend.

    The default constructor parameter preserves existing explicit test and service
    injections. Backend changes require a coordinated restart of inventory users.
    """
    name = _selected(cfg)
    url = cfg["spoolman_url"]
    if names_spoolman(cfg):
        raise ValueError(RECOVERY_LINE)  # the Hub fails closed; nothing here may reach a Spoolman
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


@dataclass(frozen=True)
class FailClosed:
    case: str  # spoolman_config, native_off or listener_off
    text: str  # one sentence for a status row
    fix: str  # the command that repairs it (RECOVERY_LINE or REPAIR_LINE)


def _unit_enabled(unit: str) -> bool | None:
    """Whether systemd has the unit enabled; None when systemd cannot be asked (not booted with it, no systemctl) or
    its checks are switched off (the no-systemd switch every other service check honours)."""
    from .apply.systemd_units import _no_systemd

    if _no_systemd() or not os.path.isdir("/run/systemd/system"):
        return None
    try:
        done = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() in ("enabled", "enabled-runtime", "static", "alias", "linked")


def fail_closed(cfg: dict) -> FailClosed | None:
    """The fail-closed state of plan 2.5 and 2.7 the Hub is in, from the settings and the unit states only (nothing
    is contacted): the settings name Spoolman, the commit was made but native is not enabled, or the listener policy
    is in the settings but its unit is not enabled. None when none applies (or the unit states cannot be read)."""
    if names_spoolman(cfg):
        return FailClosed("spoolman_config", "The settings still name Spoolman, which this program cannot run.",
                          RECOVERY_LINE)
    if cfg.get("inventory_backend") != "native":
        return None
    if _unit_enabled(NATIVE_UNIT) is False:
        return FailClosed("native_off", "The built-in inventory is not switched on, so the Hub cannot reach its stock.",
                          REPAIR_LINE)
    if cfg.get("native_moonraker") is not None:
        from .moonraker_takeover import UNIT

        if _unit_enabled(UNIT) is False:
            return FailClosed("listener_off", "Klipper printers cannot report filament use: the listener is not "
                                              "switched on.", REPAIR_LINE)
    return None
