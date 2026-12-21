"""Read-only advice for configured Klipper printers without an Orca build request."""
from __future__ import annotations

from .. import config, moved_store
from ..bridge import registry
from ..bridge.klipper import detect, hardware
from . import generate, index


def _requests(cfg, printers):
    """Use build validation and first-name-wins order, retaining only explicit labels."""
    models = [p.model for p in printers if p.model] if cfg.get("presets_orca") is True else []
    bambu, _ = generate.orca_printers(models, [], bambu_nozzles=cfg.get("presets_orca_nozzles"))
    seen = {target.name for target in bambu}
    entries = cfg.get("slicer_printers") or []
    for entry in entries if isinstance(entries, list) else [entries]:
        valid, _ = generate.orca_printers([], [entry])
        if valid and valid[0].name not in seen:
            target = valid[0]
            seen.add(target.name)
            yield target, target.label if entry.get("label") is not None else None


def _covered(printer, requests, hw):
    from ..bridge.klipper.manager import printer_dir

    name = registry.display_name(printer)
    saved = detect.read(printer_dir(printer.serial) / "detected.xml")
    model = hw.model(saved.model_key if saved else printer.model)
    for target, label in requests:
        if name in (target.name, label):
            return True
        for nozzle in target.nozzles:
            # Overrides use the exact key passed to the generator, even for equal numeric sizes.
            names = (target.name, target.compat.get(nozzle))
            if any(index._same_nozzle(nozzle, m.nozzle) and m.printer in names for m in model.orca):
                return True
    return False


def needed(cfg: dict | None = None) -> bool:
    """Return only an advisory flag, never printer details or a new build problem."""
    try:
        printers = list(registry.peek().values())
        klipper = [p for p in printers if p.configured and p.family == "klipper"]
        if not klipper:
            return False
        requests = list(_requests(config.load() if cfg is None else cfg, printers))
        if not requests:
            return True
        hw = hardware.load()
        return any(not _covered(p, requests, hw) for p in klipper)
    except moved_store.Unreachable:
        raise                   # a database that does not answer is never "no advice needed"
    except (OSError, ValueError, registry.RegistryError, hardware.KlipperHardwareError):
        # A failed advisory read must not mask a build's own diagnostics.
        return False
