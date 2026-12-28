"""Printer families: one interface for Bambu and Klipper printers, and the dispatcher that routes by the registry.

`Printers(bambu, klipper)` is what `api.create_app(printers=...)` receives. Every call the API makes about one printer
(`state`, `summary`, `status`, `command`, `wait_settled`) goes to the family named by that printer's registry entry
(`registry.Printer.family`, default "bambu"); `sync`, `start` and `stop` reach both. Anything else (`wait_report`,
`set_slot`, `add_listener` ...) is the Bambu Manager's own: `loading`, `usage.Tracker`, `mapping` and `LayoutWatch`
keep receiving the real Bambu Manager, unchanged. A family whose module is off is `None`: its printers read as
`not_configured` and actions raise `ModuleOff`.

`PrinterFamily` is the interface a family offers the API (the Klipper family implements all of it; the Bambu
`Manager` covers the per-printer reads, and its loads, usage and mapping stay in `loading`, `usage` and `mapping`).
Klipper usage entries have ids starting with `KLIPPER_ENTRY` ("k-"): Moonraker recorded them, the kit cannot undo them.
"""
from __future__ import annotations

import logging
from typing import Mapping, Protocol

from spoolwarden.core.registry import ContributionRegistry

from . import registry
from .. import demo

KLIPPER_ENTRY = "k-"
log = logging.getLogger(__name__)


class ModuleOff(Exception):
    """The printer's family module is switched off."""

    def __init__(self, family: str):
        super().__init__(f"the {family} module is off")
        self.family = family


class PrinterFamily(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def sync(self) -> None: ...
    def state(self, pid: str) -> str: ...
    def summary(self, pid: str) -> dict | None: ...
    def status(self, pid: str) -> dict | None: ...
    def command(self, pid: str, action: str) -> dict: ...
    def wait_settled(self, pid: str, timeout: float) -> str: ...
    def load(self, sm, pid: str, label: str, spool_id: int, dry: bool, *, sealed_location: str) -> dict: ...
    def unload(self, sm, pid: str, label: str, dry: bool, *, sealed_location: str) -> dict: ...
    def usage(self, pid: str, days: float, *, evidence=False) -> list[dict]: ...
    def camera_kind(self, pid: str) -> str | None: ...
    def camera_url(self, pid: str) -> str | None: ...
    def verified(self, pid: str) -> bool: ...


def is_klipper_entry(entry_id: str) -> bool:
    return isinstance(entry_id, str) and entry_id.startswith(KLIPPER_ENTRY)


class Printers:
    def __init__(self, bambu=None, klipper=None, *, providers: Mapping[str, PrinterFamily] | None = None):
        self.bambu, self.klipper = bambu, klipper
        self._providers: ContributionRegistry[PrinterFamily | None] = ContributionRegistry()
        self._providers.register("bambu", bambu)
        self._providers.register("klipper", klipper)
        for name, provider in (providers or {}).items():
            self._providers.register(name, provider)
        self._providers.seal()
        # Production reads share these providers and their existing connection lifetimes.
        from ..plugins.print_management.fleet import FleetObservations
        self.production_fleet = FleetObservations(self)

    def family_of(self, pid: str, *, missing: str = "bambu") -> str:
        p = registry.load().get(pid)
        return p.family if p is not None else missing

    def provider_for(self, family_name: str):
        """Return the active provider, or None for unknown or disabled families."""
        try:
            return self._providers.get(family_name)
        except KeyError:
            return None

    def production_dispatch_port(self, pid: str):
        """Return the reviewed family dispatch port without falling back for unknown printers."""
        family = self.family_of(pid, missing="")
        if family not in ("klipper", "bambu"):
            return None
        provider = self.provider_for(family)
        factory = getattr(provider, "production_dispatch_port", None)
        return factory(pid) if callable(factory) else None

    def extension_names(self) -> tuple[str, ...]:
        return tuple(name for name in self._providers.keys()
                     if name not in ("bambu", "klipper") and self.provider_for(name) is not None)

    def extension_provider(self, name: str):
        if name not in self.extension_names() or demo.is_on():
            raise ModuleOff(name)
        return self.provider_for(name)

    def extension_catalogue(self) -> list[dict]:
        """Advertise supported operations, not credentials or authorization."""
        if demo.is_on():
            return []
        operations = ("discover", "onboard", "state", "summary", "status", "command",
                      "load", "unload", "clear", "usage", "camera_source")
        return [{"family": name, "operations": [op for op in operations
                 if callable(getattr(self.provider_for(name), op, None))]}
                for name in self.extension_names()]

    def _of(self, pid: str):
        fam = self.family_of(pid)
        return fam, None if fam not in ("bambu", "klipper") and demo.is_on() else self.provider_for(fam)

    def _extension_read(self, fam, provider, pid, operation):
        if provider is None or demo.is_on():
            return None
        try:
            reader = getattr(provider, operation, None)
            return reader(pid) if callable(reader) else None
        except Exception:
            log.warning("printer provider %s: %s failed", fam, operation)
            return None

    def state(self, pid: str) -> str:
        fam, f = self._of(pid)
        if fam not in ("bambu", "klipper"):
            from .provider_status import normalized_state

            return normalized_state(self._extension_read(fam, f, pid, "state"))
        return "not_configured" if f is None else f.state(pid)

    def summary(self, pid: str):
        fam, f = self._of(pid)
        if fam not in ("bambu", "klipper"):
            from .provider_status import normalize

            return normalize(self._extension_read(fam, f, pid, "summary"), brief=True)
        return None if f is None else f.summary(pid)

    def status(self, pid: str):
        fam, f = self._of(pid)
        if fam not in ("bambu", "klipper"):
            from .provider_status import normalize

            return normalize(self._extension_read(fam, f, pid, "status"))
        return None if f is None else f.status(pid)

    def extension_controls(self, pid: str) -> tuple[str, ...]:
        """Advisory, per-printer controls; request authorization remains outside."""
        from .provider_status import commands
        fam, provider = self._of(pid)
        if fam in ("bambu", "klipper") or provider is None:
            return ()
        return commands(self._extension_read(fam, provider, pid, "controls"))

    def command(self, pid: str, action: str) -> dict:
        from .. import work_admission
        try:
            with work_admission.command(pid):
                return self._dispatch_command(pid, action)
        except work_admission.WorkBusy:
            raise NotSupported("Printer maintenance is in progress") from None

    def _dispatch_command(self, pid: str, action: str) -> dict:
        from ..plugins.print_management import control_gate

        with control_gate.acquire_printer(pid, action):
            return self._dispatch_command_inner(pid, action)

    def _dispatch_command_inner(self, pid: str, action: str) -> dict:
        fam, f = self._of(pid)
        if f is None:
            raise ModuleOff(fam)
        if fam not in ("bambu", "klipper"):
            from .provider_status import commands
            if action not in commands(self._extension_read(fam, f, pid, "controls")):
                raise NotSupported("this printer does not support that control")
            if demo.is_on():
                raise ModuleOff(fam)
            # Provider must check current printer state, native authorization
            # and connection identity at dispatch, not trust the advisory list.
            reply = f.command(pid, action)
            if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
                raise NotSupported("invalid printer control response")
            # Never return native replies or exception payloads to clients.
            return {"ok": reply["ok"], "reply": {} if reply["ok"] else {"reason": "refused"}}
        return f.command(pid, action)

    def wait_settled(self, pid: str, timeout: float) -> str:
        fam, f = self._of(pid)
        return "not_configured" if f is None else f.wait_settled(pid, timeout)

    def _each(self, name: str) -> None:
        for key in self._providers.keys():
            f = self._providers.get(key)
            if key not in ("bambu", "klipper") and demo.is_on() and name != "stop":
                continue
            if f is not None and hasattr(f, name):
                if key in ("bambu", "klipper") or name == "start":
                    getattr(f, name)()
                else:
                    try:
                        getattr(f, name)()
                    except Exception:
                        # A contributed provider's sync/stop failure must not
                        # prevent other families from refreshing or stopping.
                        log.warning("printer provider %s: %s failed", key, name)

    def sync(self) -> None:
        self._each("sync")

    def start(self) -> None:
        self._each("start")

    def stop(self) -> None:
        self._each("stop")

    def __getattr__(self, name: str):
        # only reached for names this class does not define: the Bambu Manager's own API
        bambu = self.__dict__.get("bambu")
        if bambu is None:
            raise AttributeError(name)
        return getattr(bambu, name)


class NotSupported(Exception):
    """The action exists for another printer family only (slot mapping is Bambu's)."""


class RecordedByMoonraker(Exception):
    """A Klipper usage entry: Moonraker recorded and deducted it; the kit cannot undo it."""


def recorded_by_moonraker_text(cfg: dict) -> str:
    """Why such an entry has no Undo, and where its spool is corrected: on the Hub when the stock is the Hub's own."""
    if cfg.get("inventory_backend") == "native":
        return ("Moonraker recorded this usage and Spoolwarden cannot undo it; correct the spool on the Hub: weigh it, "
                "then open it under Spools and choose Update weight, or run spoolwarden spool weigh <number> <grams>")
    return "Moonraker recorded this usage in Spoolman; correct it in Spoolman (Spoolwarden cannot undo it)"

