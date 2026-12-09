"""Toolchangers and IDEX printers: one spool per tool, kept by the printer pack's tool-spool macro, which a pack keeps
under the new family's name (the prefixes in `newnames`) and under the old one.

The macro and its variable names come from the system's `<spool-var macro var>` (`var` holds `{tool}`); tool n's
extruder is `extruder` for 0 and `extruder<n>` otherwise, so the active tool is the one whose extruder is
`toolhead.extruder`.

A printer whose pack predates the new family has only the old names. So the set and clear gcode, which the shipped
hardware file writes in the new family, goes out in the new family only when the printer shows the new macro; otherwise
its macro name is turned back into the old family, which every pack answers to.
"""
from __future__ import annotations

from .... import newnames
from .base import Adapter, SlotState, UnitState, UnknownSlot, fill, say_for, spool_value


def _tool(label, model):
    for s in model.slots:
        if s.label == label:
            return s
    raise UnknownSlot(f"no tool {label} (tools: {', '.join(s.label for s in model.slots) or 'none'})")


def _var(system, n: int) -> str:
    return (system.spool_var or "t{tool}").replace("{tool}", str(n)).lower()


FAMILIES = (("_FK_", newnames.MACRO_PREFIX_HIDDEN), ("FK_", newnames.MACRO_PREFIX))  # (old, new) macro prefixes; hidden first


def _twin(name: str) -> tuple[str, str] | None:
    """(old-family name, new-family name) of a macro name with either family's prefix, else None."""
    for old, new in FAMILIES:
        if name.startswith(old):
            return name, new + name[len(old):]
        if name.startswith(new):
            return old + name[len(new):], name
    return None


def _macro(system) -> str:
    return f"gcode_macro {system.spool_var_macro or newnames.MACRO_PREFIX_HIDDEN + 'TOOL_SPOOLS'}"


def _macros(system) -> tuple[str, ...]:
    """The macro objects that may hold the spools, the old family first, whichever family the system names. A name
    with neither family's prefix has no twin. A printer that has only one of them answers from that one."""
    head, _, name = _macro(system).partition(" ")
    pair = _twin(name)
    return tuple(f"{head} {n}" for n in pair) if pair else (f"{head} {name}",)


def _for_printer(gcode: str, status, system) -> str:
    """The gcode in the family the printer answers to: a leading new-family macro name goes out under its old name
    unless the printer shows the new tool-spool macro (an earlier pack has only the old names; a current one has
    both, and the old names stay its aliases for good)."""
    macros = _macros(system)
    if len(macros) == 2 and (status or {}).get(macros[1]):
        return gcode
    word, sep, rest = gcode.partition(" ")
    pair = _twin(word)
    return pair[0] + sep + rest if pair and word == pair[1] else gcode


def _spool_of(status, system, n: int):
    """Tool n's raw spool value from the first of the macros that holds its variable (old family first)."""
    var = _var(system, n)
    for macro in _macros(system):
        held = status.get(macro) or {}
        if var in held:
            return held[var]
    return None


class Toolchanger(Adapter):
    name = "toolchanger"
    publishes_lane_data = True

    def objects(self, model, system):
        return {**{m: None for m in _macros(system)}, "toolhead": None}

    def read(self, status, spool_id, db, model, system, hw):
        active = (status.get("toolhead") or {}).get("extruder")
        units = []
        for i, s in enumerate(model.slots):
            ext = "extruder" if s.n == 0 else f"extruder{s.n}"
            units.append(UnitState(i, s.label, "toolhead",
                                   [SlotState(s.label, say_for(s, hw), spool_value(_spool_of(status, system, s.n)),
                                              active == ext, None)]))
        return units

    def spool_on(self, status, spool_id, db, label, model, system):
        s = _tool(label, model)
        return spool_value(_spool_of(status, system, s.n))

    def set_gcode(self, label, spool_id, model, system, hw, status=None):
        return _for_printer(fill(system.set_gcode, tool=_tool(label, model).n, spool=spool_id), status, system)

    def clear_gcode(self, label, model, system, hw, status=None):
        return _for_printer(fill(system.clear_gcode, tool=_tool(label, model).n), status, system)
