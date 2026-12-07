"""B3: the Hub bridge accepts the new name beside the old one: Klipper macro families, the lane `source` value, the Bambu
calibration-job prefix, and the backup names a restore reads."""
import pytest

from filament_kit import newnames
from filament_kit.backup import policy
from filament_kit.bridge import usage
from filament_kit.bridge.klipper import adapters, lanes
from filament_kit.bridge.klipper import hardware as kh


@pytest.fixture(autouse=True)
def etc(tmp_path, monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_ETC", raising=False)
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    kh._reset_cache()
    yield
    kh._reset_cache()


def _m1d():
    hw = kh.load()
    return hw.model("sovol-m1d"), hw.system("tool-macros"), hw


def _status(old=None, new=None):
    """A Moonraker status for the M1D with the spool variables in the old macro, the new macro, or both."""
    out = {"print_stats": {"state": "standby"}, "toolhead": {"extruder": "extruder5"}}
    if old is not None:
        out["gcode_macro _FK_TOOL_SPOOLS"] = old
    if new is not None:
        out[f"gcode_macro {newnames.MACRO_PREFIX_HIDDEN}TOOL_SPOOLS"] = new
    return out


def _spools(units):
    return {u.label: u.slots[0].spool_id for u in units}


# ---- Klipper macro families -------------------------------------------------------------------------------------

def test_the_bridge_asks_for_both_macro_families():
    m, s, _hw = _m1d()
    objs = adapters.get("toolchanger").objects(m, s)
    assert "gcode_macro _FK_TOOL_SPOOLS" in objs and f"gcode_macro {newnames.MACRO_PREFIX_HIDDEN}TOOL_SPOOLS" in objs and "toolhead" in objs


def test_spools_are_read_from_the_old_macro_the_new_macro_or_both():
    m, s, hw = _m1d()
    a = adapters.get("toolchanger")
    only_old = _spools(a.read(_status(old={"t0": 3}), None, None, m, s, hw))
    only_new = _spools(a.read(_status(new={"t0": 4}), None, None, m, s, hw))
    assert only_old["L"] == 3 and only_new["L"] == 4
    assert a.spool_on(_status(new={"t3": 12}), None, None, "C3", m, s) == 12
    assert a.spool_on(_status(old={"t3": 11}), None, None, "C3", m, s) == 11


def test_when_both_macros_hold_a_variable_the_old_family_is_read_first():
    m, s, hw = _m1d()
    a = adapters.get("toolchanger")
    got = _spools(a.read(_status(old={"t0": 3}, new={"t0": 4, "t1": 7}), None, None, m, s, hw))
    assert got["L"] == 3 and got["C1"] == 7           # t0 from the old macro; t1 only the new one holds


def test_the_set_and_clear_gcode_is_the_old_name_which_both_pack_generations_answer_to():
    m, s, hw = _m1d()
    a = adapters.get("toolchanger")
    assert a.set_gcode("C3", 12, m, s, hw) == "FK_SET_TOOL_SPOOL TOOL=3 ID=12"
    assert a.clear_gcode("L", m, s, hw) == "FK_SET_TOOL_SPOOL TOOL=0 ID=0"


def test_a_system_with_its_own_macro_name_gets_no_twin():
    from filament_kit.bridge.klipper.adapters import toolchanger
    custom = type("S", (), {"spool_var_macro": "MY_SPOOLS", "spool_var": None})()
    assert toolchanger._macros(custom) == ("gcode_macro MY_SPOOLS",)
    plain = type("S", (), {"spool_var_macro": "FK_TOOL_SPOOLS", "spool_var": None})()
    assert toolchanger._macros(plain) == ("gcode_macro FK_TOOL_SPOOLS", f"gcode_macro {newnames.MACRO_PREFIX}TOOL_SPOOLS")


def test_lanes_are_recognised_under_the_old_and_the_new_source_value():
    assert lanes.SOURCE == "filament-kit" and "spoolwarden" in lanes.SOURCES and "filament-kit" in lanes.SOURCES
    assert lanes.kit_written({"lane0": {"source": "filament-kit"}, "lane1": {"source": "spoolwarden"}}) is True
    assert lanes.kit_written({"lane0": {"source": "afc"}}) is False


# ---- Bambu calibration job --------------------------------------------------------------------------------------

def test_the_calibration_job_is_skipped_under_the_old_prefix_forever_and_the_new_one():
    assert usage.CALIB_PREFIX == "fk-calib-"
    for subtask in ("fk-calib-01S00A", "fk-calib-01S00A-0a0b0c", newnames.CALIB_PREFIX + "01S00A", newnames.CALIB_PREFIX + "01S00A-0a0b0c"):
        assert subtask.startswith(usage.CALIB_PREFIXES)
    assert not "benchy".startswith(usage.CALIB_PREFIXES)


# ---- backup names ----------------------------------------------------------------------------------------------

def test_a_restore_still_maps_the_old_member_roots_and_reads_both_backup_name_prefixes():
    assert [name for name, _folder in policy.roots()] == [
        "etc/filament-kit", "var/lib/filament-kit", "var/lib/filament-kit-web", "etc/filament-kit-station"]
    stamp = "abc-20261207-1015-v0.7.6.zip"
    for prefix in ("filament-kit-backup", "spoolwarden-backup", "pre-restore"):
        assert policy.NAME.fullmatch(f"{prefix}-{stamp}") and policy.NAME.fullmatch(f"{prefix}-{stamp}.enc")
    assert not policy.NAME.fullmatch(f"other-{stamp}")
