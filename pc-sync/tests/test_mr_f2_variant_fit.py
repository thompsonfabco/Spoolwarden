"""Finding F2 (client half): the late-edit check compares the Hub's carried value with the live value like with like.

Orca Slicer saved an owner's edit with one entry per extruder variant (6), while the printer's presets have one variant.
The Hub carries the edit and fits each list to the preset's variants (`profiles/generate.py` `_fit_variants`: by
variant name, else the first entry), in the build and in its `orca_inapp` record. The installer compared that fitted
value with the unfitted live list, called every such key "edited after the build was made" and refused every build.
It now fits the live value the same way before comparing. A live value that still differs after the fit is still late.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sw_sync import installer

NAME = "Brand PETG-CF @Printer 0.6"  # the preset the owner edited in Orca Slicer
STD = "Direct Drive Standard"  # the printer's one extruder variant
SIX = [STD, "Direct Drive High Flow", "Bowden Standard", "Bowden High Flow", "Hybrid Standard",
       "Hybrid High Flow"]  # the variants Orca Slicer saved the edit with


def _preset(variants: list[str], temps: list[str], speed: list[str]) -> dict:
    return {"name": NAME, "filament_extruder_variant": variants, "nozzle_temperature": temps,
            "filament_max_volumetric_speed": speed, "filament_type": ["PETG"]}


SNAP = _preset([STD], ["240"], ["12"])  # the installed build: one variant
LIVE = _preset(SIX, ["260", "250", "250", "250", "250", "250"],
               ["50", "11.5", "11.5", "11.5", "11.5", "11.5"])  # the owner's edit as Orca Slicer saved it


def _run(tmp_path: Path, build: dict, record: dict) -> list[str]:
    for d, data in (("stage", build), ("live", LIVE), ("snap", SNAP)):
        (tmp_path / d).mkdir()
        (tmp_path / d / f"{NAME}.json").write_text(json.dumps(data), encoding="utf-8")
    t = installer._Target(installer.ORCA, "orca", tmp_path / "stage", tmp_path / "live", tmp_path / "snap",
                          tmp_path / "half", staged=[NAME])
    stop: list[str] = []
    installer._check(t, set(), record, set(), [], stop)
    return stop


def _hub_build(temps: list[str], speed: list[str]) -> tuple[dict, dict]:
    """The build the Hub makes: the live variant list carried, each other list fitted to the one variant."""
    carried = list(LIVE["filament_extruder_variant"])
    build = _preset(carried, temps, speed)
    return build, {NAME: {"nozzle_temperature": temps, "filament_max_volumetric_speed": speed,
                          "filament_extruder_variant": carried}}


def test_a_fitted_carry_of_the_live_edit_is_not_a_late_edit(tmp_path):
    build, record = _hub_build(["260"], ["50"])
    assert _run(tmp_path, build, record) == []


def test_the_fit_is_by_variant_name_not_position(tmp_path):
    global LIVE
    saved = LIVE
    LIVE = dict(saved, filament_extruder_variant=list(reversed(SIX)))       # STD is now the last entry
    try:
        build, record = _hub_build(["250"], ["11.5"])
        assert _run(tmp_path, build, record) == []
    finally:
        LIVE = saved


@pytest.mark.parametrize("temps,speed", [(["255"], ["50"]), (["260"], ["49"])])
def test_a_live_value_that_differs_after_the_fit_is_still_late(tmp_path, temps, speed):
    build, record = _hub_build(temps, speed)
    stop = _run(tmp_path, build, record)
    assert len(stop) == 1 and "edited in Orca Slicer after the build was made" in stop[0]
