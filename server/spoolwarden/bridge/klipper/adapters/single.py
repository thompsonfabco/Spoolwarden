"""One extruder: the slot is Moonraker's active spool (`SET_ACTIVE_SPOOL` / `CLEAR_ACTIVE_SPOOL`), and it is filled
or empty as the printer's filament switch sensors say."""
from __future__ import annotations

import re

from .. import hardware as kh
from .base import Adapter, SlotState, UnitState, UnknownSlot, fill, say_for, spool_value


SWITCH = "filament_switch_sensor "    # only a switch says whether filament is there; a motion sensor says so at rest too
EXTRUDER = re.compile(r"extruder\d*")    # an extruder of the printer (not an `extruder_stepper`)


def _present(status) -> bool | None:
    """What the switched-on filament switch sensors all say; None when there are none, they disagree, or the printer
    has several extruders (no sensor can then be told to be this slot's)."""
    if sum(bool(EXTRUDER.fullmatch(k)) for k in status) > 1:
        return None
    seen = {v["filament_detected"] for k, v in status.items()
            if k.startswith(SWITCH) and isinstance(v, dict) and v.get("enabled") is not False
            and isinstance(v.get("filament_detected"), bool)}
    return seen.pop() if len(seen) == 1 else None


def _slot(model) -> kh.Slot:
    return model.slots[0] if model.slots else kh.Slot(0, "T0", None)


class Single(Adapter):
    name = "single"

    def _check(self, label, model) -> None:
        if label != _slot(model).label:
            raise UnknownSlot(f"no slot {label} (this printer has one: {_slot(model).label})")

    def read(self, status, spool_id, db, model, system, hw):
        s = _slot(model)
        printing = (status.get("print_stats") or {}).get("state") == "printing"
        return [UnitState(0, s.label, "toolhead",
                          [SlotState(s.label, say_for(s, hw), spool_value(spool_id), printing, _present(status))])]

    def spool_on(self, status, spool_id, db, label, model, system):
        self._check(label, model)
        return spool_value(spool_id)

    def set_gcode(self, label, spool_id, model, system, hw, status=None):
        self._check(label, model)
        return fill(system.set_gcode, spool=spool_id)

    def clear_gcode(self, label, model, system, hw, status=None):
        self._check(label, model)
        return fill(system.clear_gcode)
