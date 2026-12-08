"""The pack's macro names: SW_ / _SW_ names, and every name an earlier pack used kept as a thin alias, so an earlier
Hub, the owner's own macros and an earlier pack's scripts keep working. The macros themselves run on real Klipper in
tools/e2e/klipper.sh; these tests check the payload text and the installer's handling of what an earlier pack wrote.
"""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]  # the printer-pack folder
sys.path.insert(0, str(PACK))

import sw_pack  # noqa: E402

CFG_FILES = ("fk_spool.cfg", "fk_spool_check.cfg", "fk_load_temp.cfg")  # the payload files that define macros
EARLIER_NAMES = {  # each earlier pack's macro name -> the macro its alias calls
    "_FK_TOOL_SPOOLS": "_SW_TOOL_SPOOLS",
    "FK_SET_TOOL_SPOOL": "SW_SET_TOOL_SPOOL",
    "_FK_TOOL_CHANGED": "_SW_TOOL_CHANGED",
    "_FK_TAG_SPOOL": "_SW_TAG_SPOOL",
    "_FK_SCAN_OK": "_SW_SCAN_OK",
    "_FK_SCAN_UNKNOWN": "_SW_SCAN_UNKNOWN",
    "_FK_ON_SPOOL_SET": "_SW_ON_SPOOL_SET",
    "FK_SPOOL_CHECK": "SW_SPOOL_CHECK",
    "_FK_SPOOL_CHECK": "_SW_SPOOL_CHECK",
    "_FK_SPOOL_MISMATCH": "_SW_SPOOL_MISMATCH",
    "_FK_LOAD_LOOKUP": "_SW_LOAD_LOOKUP",
    "_FK_SPOOL_TEMP": "_SW_SPOOL_TEMP",
}
SECTION = re.compile(r"(?ms)^\[gcode_macro (\S+)\]\n(.*?)(?=^\[|\Z)")  # a macro's name and its body


def _macros():
    found = {}
    for name in CFG_FILES:
        for macro, body in SECTION.findall((PACK / "cfg" / name).read_text(encoding="utf-8")):
            assert macro not in found, macro
            found[macro] = body
    return found


def _gcode(body):
    lines = re.split(r"(?m)^gcode:\n", body, maxsplit=1)[1].splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def test_every_earlier_name_is_a_thin_alias_of_the_new_one():
    macros = _macros()
    for old, new in EARLIER_NAMES.items():
        assert new in macros, new
        assert old in macros, old
        calls = [line for line in _gcode(macros[old]) if not line.startswith("{%")]
        assert calls and all(line.split()[0] == new for line in calls), (old, calls)


def test_the_new_macros_never_call_an_earlier_name():
    """Calls go new -> old only through the aliases; the new macros only keep the earlier variables equal."""
    macros = _macros()
    for macro, body in macros.items():
        if macro in EARLIER_NAMES:
            continue
        for line in _gcode(body):
            word = line.split()[0]
            assert word not in EARLIER_NAMES, (macro, line)


@pytest.mark.parametrize("old,new,variables", [
    ("_FK_TOOL_SPOOLS", "_SW_TOOL_SPOOLS", ["t{}".format(n) for n in range(16)]),
    ("_FK_LOAD_LOOKUP", "_SW_LOAD_LOOKUP", ["pending", "id", "temp"]),
    ("FK_SPOOL_CHECK", "SW_SPOOL_CHECK", ["mode"]),
])
def test_the_earlier_macros_keep_the_variables_an_earlier_hub_reads(old, new, variables):
    macros = _macros()
    for v in variables:
        assert "\nvariable_{}:".format(v) in "\n" + macros[old], (old, v)
        assert "\nvariable_{}:".format(v) in "\n" + macros[new], (new, v)


def test_every_variable_write_goes_to_both_names():
    """Whatever sets a new macro's variable sets the earlier macro's too, so the two never differ."""
    text = "".join((PACK / "cfg" / name).read_text(encoding="utf-8") for name in CFG_FILES)
    for old, new in (("_FK_TOOL_SPOOLS", "_SW_TOOL_SPOOLS"), ("FK_SPOOL_CHECK", "SW_SPOOL_CHECK")):
        assert text.count("MACRO={} ".format(new)) == text.count("MACRO={} ".format(old)) > 0, old
    # _SW_LOAD_LOOKUP / _FK_LOAD_LOOKUP are set in a loop over both names
    assert text.count('{% for macro in ["_SW_LOAD_LOOKUP", "_FK_LOAD_LOOKUP"] %}') == 2


def test_saved_values_are_written_in_both_families_and_read_old_first():
    """An earlier pack, after a rollback, reads and writes only fk_*; so on restore the fk_* value is the newer one
    whenever it exists."""
    spool = (PACK / "cfg" / "fk_spool.cfg").read_text(encoding="utf-8")
    assert "SAVE_VARIABLE VARIABLE=sw_t{tool}" in spool and "SAVE_VARIABLE VARIABLE=fk_t{tool}" in spool
    assert "(sv[old] if old in sv else sv[new])" in spool
    check = (PACK / "cfg" / "fk_spool_check.cfg").read_text(encoding="utf-8")
    assert "SAVE_VARIABLE VARIABLE=sw_spool_check" in check and "SAVE_VARIABLE VARIABLE=fk_spool_check" in check
    assert 'sv.fk_spool_check if "fk_spool_check" in sv else sv.sw_spool_check' in check


def test_the_shell_command_names_stay():
    """A managed update replaces the payload but not the glue an earlier pack wrote, which names these commands."""
    assert "[gcode_shell_command fk_spool_check]" in (PACK / "cfg" / "fk_spool_check.cfg").read_text()
    assert "[gcode_shell_command fk_load_temp]" in (PACK / "cfg" / "fk_load_temp.cfg").read_text()


OLD_FEEDBACK = (  # scan feedback as an earlier managed pack saved it, with the owner's own gcode
    "[gcode_macro _FK_SCAN_OK]\ndescription: a tag matched\ngcode:\n  MY_LED_GREEN\n\n\n"
    "[gcode_macro _FK_SCAN_UNKNOWN]\ndescription: no match\ngcode:\n  MY_LED_RED\n\n\n"
)


@pytest.fixture
def payload(tmp_path):
    """A payload whose runtime feedback file is cut from cfg/fk_spool.cfg as tools/build_printer_pack.py cuts it."""
    spool = (PACK / "cfg" / "fk_spool.cfg").read_text(encoding="utf-8")
    start, end = spool.index("[gcode_macro _SW_SCAN_OK]"), spool.index("[gcode_macro _SW_ON_SPOOL_SET]")
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "fk_scan_feedback.cfg").write_text(spool[start:end], encoding="utf-8")
    return tmp_path


def _pack(tmp_path, payload):
    p = sw_pack.Pack(str(tmp_path / "printer_data"), "http://localhost:7125", home=str(tmp_path), out=lambda s: None)
    p.payload = str(payload)
    return p


def test_feedback_an_earlier_pack_saved_keeps_the_owners_gcode_under_the_new_names(tmp_path, payload):
    out = _pack(tmp_path, payload).current_scan_feedback(OLD_FEEDBACK)
    assert "[gcode_macro _SW_SCAN_OK]\ndescription: a tag matched\ngcode:\n  MY_LED_GREEN\n" in out
    assert "[gcode_macro _SW_SCAN_UNKNOWN]\ndescription: no match\ngcode:\n  MY_LED_RED\n" in out
    assert out.count("MY_LED_GREEN") == 1 and out.count("MY_LED_RED") == 1
    sections = dict(SECTION.findall(out))
    assert set(sections) == {"_SW_SCAN_OK", "_SW_SCAN_UNKNOWN", "_FK_SCAN_OK", "_FK_SCAN_UNKNOWN"}
    assert _gcode(sections["_FK_SCAN_OK"]) == ["_SW_SCAN_OK ID={params.ID|default(0)}"]
    assert _gcode(sections["_FK_SCAN_UNKNOWN"]) == ["_SW_SCAN_UNKNOWN"]


def test_feedback_already_in_the_new_names_is_kept_as_it_is(tmp_path, payload):
    p = _pack(tmp_path, payload)
    current = p.current_scan_feedback(OLD_FEEDBACK)
    assert p.current_scan_feedback(current) == current
    assert p.current_scan_feedback(None) is None


@pytest.mark.parametrize("names", [("SPOOLWARDEN_PACK_MOONRAKER",), ("FK_PACK_MOONRAKER",),
                                   ("SPOOLWARDEN_PACK_MOONRAKER", "FK_PACK_MOONRAKER")])
@pytest.mark.parametrize("script", ["fk_spool_check.py", "fk_load_temp.py"])
def test_the_scripts_read_the_moonraker_address_under_either_name(monkeypatch, script, names):
    monkeypatch.delenv("SPOOLWARDEN_PACK_MOONRAKER", raising=False)
    monkeypatch.delenv("FK_PACK_MOONRAKER", raising=False)
    for i, name in enumerate(names):
        monkeypatch.setenv(name, "http://printer.example:{}".format(7000 + i))
    spec = importlib.util.spec_from_file_location("names_" + script[:-3], PACK / "scripts" / script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.MOONRAKER == "http://printer.example:7000"         # the first name given; the new one wins


def test_what_the_pack_writes_for_nfc2klipper_calls_only_names_every_pack_defines():
    """An earlier pack never rewrites nfc2klipper.cfg: after a rollback it must still call macros that pack has."""
    upstream = 'setting_gcode = """\nSET_ACTIVE_SPOOL ID={spool}\n"""\nclearing_gcode = """\nCLEAR\n"""\n'
    out = sw_pack.nfc_config(upstream, "tty:USB0:pn532", "", "http://localhost:7125", False)
    gcode = re.search(r'(?ms)^setting_gcode = """\n(.*?)"""', out).group(1).split()
    words = [w for w in gcode if not w.startswith("ID=")]
    assert words == [sw_pack.OWN_PREFIX + "TAG_SPOOL", sw_pack.OWN_PREFIX + "SCAN_OK"]
    assert all(w in EARLIER_NAMES for w in words)      # EARLIER_NAMES spells the earlier names out


def test_the_owner_facing_prefix_is_the_earlier_one():
    assert all(old.startswith(sw_pack.OWN_PREFIX) for old in EARLIER_NAMES if old.startswith("_"))
