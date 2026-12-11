"""Finding F2, rework 1: the cycle after the first fitted install.

The first fitted build carries the owner's 6-name filament_extruder_variant with 1-entry lists, and that build becomes
the installed snapshot, so the snapshot no longer says which variants the Hub fits to. The Hub writes the printer's
variants on every preset it generates (profiles/generate.py, the generated `filament_extruder_variant`), and only a
carried edit replaces them; the build's other presets for the same printer still hold them. The installer takes the
variants those presets agree on. With none, or with presets that disagree, nothing is fitted and the edit stays late.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sw_sync import installer

NAME = "Brand PETG-CF @Printer 0.6"  # the preset the owner edited twice in Orca Slicer
OTHER = "Brand PLA @Printer 0.6"  # a preset of the same build for the same printer that the owner never edited
COMPAT = ["Printer 0.6 nozzle"]  # the printer preset both belong to
STD = "Direct Drive Standard"  # the printer's one extruder variant
SIX = [STD, "Direct Drive High Flow", "Bowden Standard", "Bowden High Flow", "Hybrid Standard",
       "Hybrid High Flow"]  # the variants Orca Slicer saves the owner's edits with


def _preset(name: str, variants: list[str], temps: list[str], speed: list[str], compat=COMPAT) -> dict:
    return {"name": name, "filament_extruder_variant": variants, "nozzle_temperature": temps,
            "filament_max_volumetric_speed": speed, "filament_type": ["PETG"], "compatible_printers": compat}


SNAP = _preset(NAME, list(SIX), ["260"], ["50"])  # the cycle-1 build as installed: 6 names, 1-entry lists
LIVE = _preset(NAME, list(SIX), ["265", "250", "250", "250", "250", "250"],
               ["40", "11.5", "11.5", "11.5", "11.5", "11.5"])  # the owner's second edit as Orca Slicer saved it


def _hub_build(temps: list[str], speed: list[str]) -> tuple[dict, dict]:
    """The Hub's next build of NAME: the live variant list carried, each other list fitted to the one variant."""
    build = _preset(NAME, list(SIX), temps, speed)
    return build, {NAME: {"nozzle_temperature": temps, "filament_max_volumetric_speed": speed,
                          "filament_extruder_variant": list(SIX)}}


def _run(tmp_path: Path, build: dict, record: dict, others: list[dict]) -> list[str]:
    for d in ("stage", "live", "snap"):
        (tmp_path / d).mkdir()
    for d, data in (("stage", build), ("live", LIVE), ("snap", SNAP)):
        (tmp_path / d / f"{NAME}.json").write_text(json.dumps(data), encoding="utf-8")
    for o in others:
        (tmp_path / "stage" / f"{o['name']}.json").write_text(json.dumps(o), encoding="utf-8")
    t = installer._Target(installer.ORCA, "orca", tmp_path / "stage", tmp_path / "live", tmp_path / "snap",
                          tmp_path / "half", staged=[NAME] + [o["name"] for o in others])
    stop: list[str] = []
    installer._check(t, set(), record, set(), [], stop)
    return stop


def test_a_second_edit_after_a_fitted_install_is_not_late(tmp_path):
    build, record = _hub_build(["265"], ["40"])
    assert _run(tmp_path, build, record, [_preset(OTHER, [STD], ["210"], ["15"])]) == []


def test_a_second_edit_that_differs_after_the_fit_is_still_late(tmp_path):
    build, record = _hub_build(["260"], ["40"])
    stop = _run(tmp_path, build, record, [_preset(OTHER, [STD], ["210"], ["15"])])
    assert len(stop) == 1 and "(nozzle_temperature)" in stop[0]


@pytest.mark.parametrize("others", [
    [],                                                                           # no other preset to read
    [_preset(OTHER, [STD], ["210"], ["15"], compat=["Another 0.6 nozzle"])],     # only another printer's
    [_preset(OTHER, [STD], ["210"], ["15"]),
     _preset("Brand ABS @Printer 0.6", ["Bowden Standard"], ["250"], ["15"])],   # two presets that disagree
])
def test_without_one_agreed_variant_list_nothing_is_fitted(tmp_path, others):
    build, record = _hub_build(["265"], ["40"])
    stop = _run(tmp_path, build, record, others)
    assert len(stop) == 1 and "nozzle_temperature, filament_max_volumetric_speed" in stop[0]


def test_a_second_edited_preset_of_the_printer_does_not_hide_the_fit(tmp_path):
    # rework 2 (review B2): another carried preset of the printer holds the owner's 6-name list too; the printer's
    # list is still the one other-preset list as long as the built value
    build, record = _hub_build(["265"], ["40"])
    others = [_preset(OTHER, [STD], ["210"], ["15"]), _preset("Brand PETG @Printer 0.6", list(SIX), ["245"], ["14"])]
    assert _run(tmp_path, build, record, others) == []
