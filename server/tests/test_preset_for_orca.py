"""profiles.preset_for for Klipper printers: the owner's Orca preset for a filament, printer and nozzle."""
import json
import os

import pytest

from spoolwarden.profiles import statexml
from spoolwarden import config, profiles
from spoolwarden.profiles import builds

import test_generate as TG
from test_builds import SUNLU, env, synced  # noqa: F401  (env is a fixture)

ORCA_NAME = "SUNLU PLA+ 2.0 @SV08 MAX 0.4 nozzle"


def _add_rows(stamp, rows):
    path = config.paths().state / "profiles" / "builds" / stamp / "BUILD.json"
    m = statexml.read(path)
    m["presets"].extend(rows)
    statexml.write_plain(path, m)
    cur = config.paths().state / "profiles" / "current.json"
    st = builds._state_stat(cur).stat()
    os.utime(builds._state_stat(cur), ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def _row(printer="Sovol SV08 MAX", nozzle="0.4", name=ORCA_NAME, **kw):
    return {"target": "orca", "name": name, "line_id": "sunlu--pla-plus-2-0", "printer": printer, "nozzle": nozzle,
            "filament_id": "GFL99", "filament_type": "PLA", "nozzle_temp_min": 200, "nozzle_temp_max": 230, **kw}


@pytest.fixture
def built(env, tmp_path, monkeypatch):
    # test_builds' env leaves FK_ETC unset; config.save must never reach the machine's /etc (nor state/opt)
    for name in ("etc", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    synced(env)
    r = builds.run_build(env, now=TG.NOW)
    assert r["ok"]
    return r["stamp"]


def test_orca_row_for_SV08(built):
    _add_rows(built, [_row()])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4, family="klipper", printer_name="SV08 MAX")
    assert got is not None
    assert (got.name, got.filament_type, got.nozzle_temp_min, got.nozzle_temp_max, got.setting_id) == (
        ORCA_NAME, "PLA", 200, 230, "")


@pytest.mark.parametrize("row_nozzle", ["1.0", "1"])
def test_1_0_mm_nozzle_finds_its_row(built, row_nozzle):
    # review A4: f"{1.0:g}" is "1" while klipper_hardware.xml and the build rows say "1.0"; compared as numbers now
    _add_rows(built, [_row(printer="Sovol SV08 MAX 1.0", nozzle=row_nozzle, name="X @SV08 MAX 1.0 nozzle")])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 1.0, family="klipper", printer_name="SV08 MAX")
    assert got is not None and got.name == "X @SV08 MAX 1.0 nozzle"
    assert profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.6, family="klipper", printer_name="SV08 MAX") is None


def test_config_compatible_printers_1_0_key(built):
    cfg = config.load()
    cfg["slicer_printers"] = [{"name": "My Sovol 1.0", "slicer": "orca", "nozzles": ["1.0"],
                               "compatible_printers": {"1.0": "Sovol SV08 MAX 1.0"}}]
    config.save(cfg)
    _add_rows(built, [_row(printer="My Sovol 1.0", nozzle="1.0", name="X @My Sovol 1.0")])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 1.0, family="klipper", printer_name="other")
    assert got is not None and got.name == "X @My Sovol 1.0"


def test_config_slicer_printers_names_the_row(built):
    # the owner's slicer_printers entry is called "My Sovol"; its compatible printers are the XML's Orca names
    cfg = config.load()
    cfg["slicer_printers"] = [{"name": "My Sovol", "slicer": "orca", "nozzles": ["0.4"], "label": "SV08 MAX",
                               "compatible_printers": {"0.4": "Sovol SV08 MAX"}}]
    config.save(cfg)
    _add_rows(built, [_row(printer="My Sovol", name="X @My Sovol 0.4")])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4, family="klipper", printer_name="SV08 MAX")
    assert got is not None and got.name == "X @My Sovol 0.4"


def test_bambu_unchanged(built):
    _add_rows(built, [_row()])
    got = profiles.preset_for(SUNLU[0], "O1D", 0.4)
    assert got is not None and got.name.endswith("@Bambu Lab H2D 0.4 nozzle")
    assert profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4) is None     # a Klipper key is no Bambu model


def test_no_orca_row_none(built):
    assert profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4, family="klipper", printer_name="SV08 MAX") is None
    _add_rows(built, [_row(nozzle="0.6")])
    assert profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4, family="klipper", printer_name="SV08 MAX") is None


def test_orca_row_missing_temps_refused(built):
    _add_rows(built, [_row(nozzle_temp_min=None)])
    assert profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", 0.4, family="klipper", printer_name="SV08 MAX") is None


def test_generic_model_has_no_orca_printer(built):
    _add_rows(built, [_row()])
    assert profiles.preset_for(SUNLU[0], "generic", 0.4, family="klipper", printer_name="Voron") is None


@pytest.mark.parametrize("nozzle", ["0.6", "1.0"])
def test_the_user_guides_entry_is_found_for_every_nozzle(built, nozzle):
    # the guide's slicer_printers entry: one name for all nozzles, and the printer registered under another name
    cfg = config.load()
    cfg["slicer_printers"] = [{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4", "0.6", "1.0"],
                               "label": "SV08 MAX"}]
    config.save(cfg)
    name = f"X @SV08 MAX {nozzle}"
    _add_rows(built, [_row(nozzle=nozzle, name=name)])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", float(nozzle), family="klipper", printer_name="SimMax")
    assert got is not None and got.name == name


@pytest.mark.parametrize("nozzle", ["0.6", "1.0"])
def test_the_printers_own_entry_is_taken_before_the_user_guides(built, nozzle):
    # two SV08 MAX: the guide's entry first, then the second printer's own; the rows are in the same order
    cfg = config.load()
    cfg["slicer_printers"] = [
        {"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4", "0.6", "1.0"], "label": "SV08 MAX"},
        {"name": "Garage MAX", "slicer": "orca", "nozzles": [nozzle], "label": "Garage",
         "compatible_printers": {nozzle: f"Sovol SV08 MAX {nozzle}"}}]
    config.save(cfg)
    _add_rows(built, [_row(nozzle=nozzle, name=f"X @SV08 MAX {nozzle}"),
                      _row(printer="Garage MAX", nozzle=nozzle, name=f"X @Garage {nozzle}")])
    got = profiles.preset_for(SUNLU[0], "SOVOL-SV08-MAX", float(nozzle), family="klipper", printer_name="Garage MAX")
    assert got is not None and got.name == f"X @Garage {nozzle}"
