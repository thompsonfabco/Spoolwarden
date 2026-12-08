"""B3: the Hub bridge accepts the new name beside the old one: Klipper macro families, the lane `source` value, the Bambu
calibration-job prefix, and the backup names a restore reads."""
import pytest

from spoolwarden import newnames
from spoolwarden.backup import policy
from spoolwarden.bridge import usage
from spoolwarden.bridge.klipper import adapters, lanes
from spoolwarden.bridge.klipper import hardware as kh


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
    from spoolwarden.bridge.klipper.adapters import toolchanger
    custom = type("S", (), {"spool_var_macro": "MY_SPOOLS", "spool_var": None})()
    assert toolchanger._macros(custom) == ("gcode_macro MY_SPOOLS",)
    plain = type("S", (), {"spool_var_macro": "FK_TOOL_SPOOLS", "spool_var": None})()
    assert toolchanger._macros(plain) == ("gcode_macro FK_TOOL_SPOOLS", f"gcode_macro {newnames.MACRO_PREFIX}TOOL_SPOOLS")


# ---- D3: the shipped hardware file names the new family -----------------------------------------------------------

NEW_SET = newnames.MACRO_PREFIX + "SET_TOOL_SPOOL"        # the pack's set-tool-spool macro in the new family
NEW_SPOOLS = newnames.MACRO_PREFIX_HIDDEN + "TOOL_SPOOLS"  # the pack's tool-spool table in the new family
OLD_HIDDEN, OLD = (old for old, _new in adapters.toolchanger.FAMILIES)   # the earlier pack's prefixes (literal above)
OLD_SET = OLD + "SET_TOOL_SPOOL"                           # the set-tool-spool macro under the earlier name
OLD_SPOOLS = OLD_HIDDEN + "TOOL_SPOOLS"                    # the tool-spool table under the earlier name


def test_the_adapters_earlier_prefixes_are_the_pack_aliases():
    assert (OLD_HIDDEN, OLD) == ("_FK_", "FK_")


def test_the_shipped_hardware_file_names_the_new_family():
    _m, s, _hw = _m1d()
    assert s.spool_var_macro == NEW_SPOOLS
    assert s.set_gcode == NEW_SET + " TOOL={tool} ID={spool}" and s.clear_gcode == NEW_SET + " TOOL={tool} ID=0"


def test_the_new_family_name_still_reads_the_old_macro_first():
    from spoolwarden.bridge.klipper.adapters import toolchanger
    m, s, hw = _m1d()
    assert toolchanger._macros(s) == (f"gcode_macro {OLD_SPOOLS}", f"gcode_macro {NEW_SPOOLS}")
    a = adapters.get("toolchanger")
    got = _spools(a.read(_status(old={"t0": 3}, new={"t0": 4, "t1": 7}), None, None, m, s, hw))
    assert got["L"] == 3 and got["C1"] == 7


def test_a_printer_that_shows_the_new_macro_gets_the_new_gcode():
    m, s, hw = _m1d()
    a = adapters.get("toolchanger")
    for st in (_status(new={"t3": 0}), _status(old={"t3": 0}, new={"t3": 0})):
        assert a.set_gcode("C3", 12, m, s, hw, st) == NEW_SET + " TOOL=3 ID=12"
        assert a.clear_gcode("L", m, s, hw, st) == NEW_SET + " TOOL=0 ID=0"


@pytest.mark.parametrize("st", [None, {}, _status(old={"t3": 0}), _status(old={"t3": 0}, new={})])
def test_a_printer_with_an_earlier_pack_or_an_unknown_one_gets_the_old_gcode(st):
    m, s, hw = _m1d()
    a = adapters.get("toolchanger")
    assert a.set_gcode("C3", 12, m, s, hw, st) == OLD_SET + " TOOL=3 ID=12"
    assert a.clear_gcode("L", m, s, hw, st) == OLD_SET + " TOOL=0 ID=0"


def test_an_override_that_names_the_old_family_keeps_its_gcode(tmp_path):
    (tmp_path / "klipper_hardware.xml").write_text(
        '<klipper-hardware version="1.1"><filament-systems>'
        f'<system key="tool-macros" adapter="toolchanger"><spool-var macro="{OLD_SPOOLS}" var="t{{tool}}"/>'
        f'<set-gcode>{OLD_SET} TOOL={{tool}} ID={{spool}}</set-gcode>'
        f'<clear-gcode>{OLD_SET} TOOL={{tool}} ID=0</clear-gcode></system>'
        '</filament-systems></klipper-hardware>', encoding="utf-8")
    kh._reset_cache()
    m, s, hw = _m1d()
    assert s.spool_var_macro == OLD_SPOOLS
    a = adapters.get("toolchanger")
    both = _status(old={"t3": 0}, new={"t3": 0})
    assert a.set_gcode("C3", 12, m, s, hw, both) == OLD_SET + " TOOL=3 ID=12"
    assert a.objects(m, s).keys() >= {f"gcode_macro {OLD_SPOOLS}", f"gcode_macro {NEW_SPOOLS}"}


def test_only_a_leading_new_family_name_is_turned_back():
    from spoolwarden.bridge.klipper.adapters import toolchanger
    s = type("S", (), {"spool_var_macro": NEW_SPOOLS, "spool_var": None})()
    assert toolchanger._for_printer("MY_TOOL_SPOOL T=1", None, s) == "MY_TOOL_SPOOL T=1"
    assert toolchanger._for_printer("RESPOND MSG=" + NEW_SET, None, s) == "RESPOND MSG=" + NEW_SET
    custom = type("S", (), {"spool_var_macro": "MY_SPOOLS", "spool_var": None})()
    assert toolchanger._for_printer(NEW_SET + " TOOL=1 ID=2", {}, custom) == OLD_SET + " TOOL=1 ID=2"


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
