"""A one-extruder Klipper printer's slot says what its filament switch sensor sees, the same on every surface."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import klipper_cli
from spoolwarden.bridge import auto_slot
from spoolwarden.bridge.klipper import hardware as kh
from spoolwarden.bridge.klipper.adapters.single import Single
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.cli import cmd_printers
from spoolwarden.web import slots as web_slots
from test_watch import SENSOR, kinds, klipper, printing, sv08, wait_for  # noqa: F401 (klipper is a fixture)
from test_watch import env, sink, store  # noqa: F401 (fixtures)

SERVER = Path(__file__).resolve().parents[1] / "spoolwarden"    # the product's folder
SECOND = "filament_switch_sensor head"                          # a second switch sensor on the same extruder
MOTION = "filament_motion_sensor encoder"                       # says "there" while nothing moves
SPOOL = {"id": 7, "name": "Blue PLA"}                           # a recorded spool, as a status carries it


def _seen(on: bool, enabled: bool = True) -> dict:
    return {"filament_detected": on, "enabled": enabled}


def _slot(fam, pid) -> dict:
    return fam.status(pid)["ams"][0]["slots"][0]


def _node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True).stdout)


def _cut(path: str, start: str, end: str) -> str:
    text = (SERVER / path).read_text(encoding="utf-8")
    return text[text.index(start):text.index(end)].replace("export ", "")


def test_the_slot_follows_the_sensor(klipper):
    fake, fam, _wt, pid = klipper
    assert _slot(fam, pid)["present"] is True
    fake.push({SENSOR: {"filament_detected": False}})
    assert wait_for(lambda: _slot(fam, pid)["present"] is False)
    fake.push({SENSOR: {"enabled": False}})
    assert wait_for(lambda: _slot(fam, pid)["present"] is None)


@pytest.mark.parametrize("status, present", [
    ({"extruder": {}, SENSOR: _seen(True), SECOND: _seen(True)}, True),
    ({"extruder": {}, SENSOR: _seen(False), SECOND: _seen(False)}, False),
    ({"extruder": {}, SENSOR: _seen(True), SECOND: _seen(False)}, None),
    ({"extruder": {}, SENSOR: _seen(True), SECOND: _seen(False, enabled=False)}, True),
    ({"extruder": {}, MOTION: _seen(True)}, None),
    ({"extruder": {}, MOTION: _seen(True), SENSOR: _seen(False)}, False),
    ({"extruder": {}}, None),
    ({"extruder": {}, "extruder_stepper belt": {}, SENSOR: _seen(True)}, True),
    ({"extruder": {}, "extruder1": {}, SENSOR: _seen(True)}, None),
])
def test_the_sensors_count_only_when_they_agree_on_one_extruder(status, present):
    hw = kh.load()
    units = Single().read(status, None, None, hw.model("generic"), hw.systems.get("single"), hw)
    assert units[0].slots[0].present is present


def test_a_sensor_gone_after_a_restart_is_not_remembered(klipper):
    fake, fam, _wt, pid = klipper
    assert _slot(fam, pid)["present"] is True
    fake.objects = [o for o in fake.objects if o != SENSOR]
    del fake.status[SENSOR]
    fam._conn(pid)._setup()
    assert _slot(fam, pid)["present"] is None


def test_a_runout_pause_and_the_job_decisions_are_as_before(klipper, store):
    fake, fam, _wt, pid = klipper
    printing(fake)
    assert wait_for(lambda: kinds(store) == ["print.started"])
    fake.push({SENSOR: {"filament_detected": False}, "print_stats": {"state": "paused"}})
    assert wait_for(lambda: kinds(store)[-1:] == ["print.runout"])
    event = store.read()["events"][-1]
    assert (event["data"]["job"], event["data"]["percent"], event["subject"]["id"]) == ("part.gcode", "40", pid)
    assert fam.live(pid)["slot"] is None
    assert wait_for(lambda: fam.production_status(pid) is not None)
    assert fam.production_status(pid)["ams"] == []
    status = fam.status(pid)
    unit = status["ams"][0]
    assert unit["slots"][0]["present"] is False
    assert not auto_slot._is_watchable_slot(status, unit, unit["slots"][0], adapter="single")
    assert not auto_slot._is_watchable_slot(status, unit, unit["slots"][0])


@pytest.mark.parametrize("present, words, cli, loaded", [
    (True, "printer_slot_unknown", "unknown", 1),
    (False, "common_empty", "empty", 0),
    (None, "slot_unknown", "unknown", 0),
])
def test_every_surface_says_the_same(present, words, cli, loaded, capsys):
    slot = {"label": "T0", "type": "", "color_hex": "", "present": present, "spool": None, "active": False}
    assert cmd_printers._slot_rows([{"slots": [slot]}])[0][1] == cli
    setup = (_cut("setup_static/setup_printers_actions.js", "export const hexOf", "export function stateWord")
             + _cut("setup_static/setup_printers_actions.js", "export function slotStrip", "function testResult"))
    page = _node(f"""
const E = (tag, ...rest) => rest, X = E;
const SW = {{ t: (key, vars) => key + JSON.stringify(vars || {{}}), swatch: () => null }};
const hooks = {{ slotsOf: () => [{json.dumps(slot)}] }}, stateWord = () => "connected";
{setup}
console.log(JSON.stringify([slotStrip({{}}), slotLines({{ name: "P" }})].map((x) => JSON.stringify(x))));
""")
    phone_code = _cut("web/static/printers-helpers.js", "export const slotsOf", "export function sheetAsk")
    phone = _node(f"""
const h = (tag, attrs, ...rest) => rest, HEX = /^[0-9A-Fa-f]{{6}}$/;
const t = (key, vars) => key + JSON.stringify(vars || {{}}), SW = {{ swatch: () => null }};
{phone_code}
const slot = {json.dumps(slot)};
console.log(JSON.stringify([slotName(slot), loadedSlot(slot)]));
""")
    assert words + "{}" in page[1] and words + "{}" in phone[0]
    assert f'\\"loaded\\":{loaded}' in page[0] or (not loaded and '\\"loaded\\":0' in page[0])
    assert phone[1] is bool(loaded)


def test_the_klipper_snapshot_words_a_filled_slot_unknown_and_an_empty_one_empty():
    slots = [{"label": label, "present": present, "spool": None} for label, present in (("A", True), ("B", False))]
    lines = klipper_cli._snapshot({"status": {"ams": [{"slots": slots}]}, "printer": {"name": "P"}})
    assert [line.split()[-1] for line in lines if line.split()[:1] in (["A"], ["B"])] == ["unknown", "empty"]


def test_an_empty_slot_with_a_recorded_spool_still_offers_unload_and_clear_on_both_pages():
    slot = {"label": "T0", "type": "", "color_hex": "", "present": False, "spool": SPOOL, "active": False}
    phone = _node(f"""
const h = (tag, attrs, ...rest) => rest, t = (key) => key, needsHub = (x) => x, disabled = () => {{}};
const SW = {{ btn: (label, o) => ({{ action: o.action, dataset: {{}} }}), swatch: () => null }};
const grams = () => null, hexOf = () => "", slotName = () => "", slotLine = () => null;
{_cut("web/static/printers-slots.js", "function slotRowNode", "export function paintSlots")}
console.log(JSON.stringify(slotRowNode({{}}, {json.dumps(slot)}, true)));
""")
    setup = _node(f"""
const E = (tag, attrs, ...rest) => rest, hx = E, plE = E, t = (key) => key, up = () => true, lineOf = () => null;
const SW = {{ btn: (label, o) => ({{ action: o.action, dataset: {{}} }}), swatch: () => null, disable: () => {{}} }};
const plhexOf = () => "", spoolName = (s) => s.name, printerName = () => "P";
{_cut("setup_static/setup_printer_live_slots.js", "const unitNode", "units.replaceChildren")}
console.log(JSON.stringify(unitNode({{ slots: [{json.dumps(slot)}] }})));
""")
    for page in (phone, setup):
        text = json.dumps(page)
        assert "common_empty" in text and '"unload"' in text and ('"clear"' in text or '"clear-slot"' in text)


SEEN_EMPTY = {"label": "T0", "type": "", "color_hex": "", "present": None, "sensor_empty": True, "active": False,
              "spool_id": 7, "spool": {"id": 7, "name": "Blue PLA", "remaining_weight": 612.0}}    # the Hub's answer
OLD_ANSWER = {key: value for key, value in SEEN_EMPTY.items() if key != "sensor_empty"}              # without the field


def test_a_spool_with_an_empty_sensor_stays_shown_and_says_so(klipper):
    fake, fam, _wt, pid = klipper
    conn = fam._conn(pid)
    with conn.lock:
        conn.spool_id = 7
    fake.push({SENSOR: {"filament_detected": False}})
    assert wait_for(lambda: _slot(fam, pid).get("sensor_empty") is True)
    assert _slot(fam, pid)["present"] is None and _slot(fam, pid)["spool_id"] == 7
    with conn.lock:
        conn.spool_id = None
    assert _slot(fam, pid)["present"] is False and "sensor_empty" not in _slot(fam, pid)


@pytest.mark.parametrize("slot, said", [(SEEN_EMPTY, True), (OLD_ANSWER, False)])
def test_the_command_line_and_the_connector_say_that_the_sensor_reads_empty(slot, said):
    row = cmd_printers._slot_rows([{"slots": [slot]}])[0]
    assert row[1] == "Blue PLA" + (" (sensor reads empty)" if said else "") and row[3] == "612 g"
    lines = "\n".join(klipper_cli._snapshot({"status": {"ams": [{"slots": [slot]}]}, "printer": {"name": "P"}}))
    assert "Blue PLA" in lines and ("sensor reads empty" in lines) is said
    kit = SimpleNamespace(get=lambda path: {"status": {"ams": [{"slots": [slot]}]}} if path.count("/") > 2
                          else {"printers": [{"id": "p", "name": "P", "family": "klipper", "configured": True}]})
    assert web_slots.bridge_slots(kit)["printers"][0]["slots"][0]["sensor_empty"] is said


@pytest.mark.parametrize("slot, said", [(SEEN_EMPTY, True), (OLD_ANSWER, False)])
def test_both_pages_show_the_spool_its_grams_and_that_the_sensor_reads_empty(slot, said):
    stubs = """const h = (tag, attrs, ...rest) => rest, E = h, X = h, hx = h, plE = h, HEX = /^[0-9A-Fa-f]{6}$/;
const t = (key, vars) => key + JSON.stringify(vars || {}), needsHub = (x) => x, disabled = () => {};
const SW = { t, btn: (label, o) => ({ action: o.action, dataset: {} }), swatch: () => null, disable: () => {} };
const hooks = {}, stateWord = () => "connected", up = () => true, lineOf = () => null, slotLine = () => null;
const spoolName = (s) => s.name, printerName = () => "P", plhexOf = () => "";
"""
    helpers = _cut("web/static/printers-helpers.js", "export const slotsOf", "export function sheetAsk")
    phone = _node(stubs + helpers + _cut("web/static/printers-slots.js", "function slotRowNode", "export function paintSlots")
                  + f"const slot = {json.dumps(slot)};\nconsole.log(JSON.stringify([slotRowNode({{}}, slot, true), slotSr(slot)]));")
    setup = (_cut("setup_static/setup_printers_actions.js", "export const hexOf", "export function stateWord")
             + _cut("setup_static/setup_printers_actions.js", "export function slotStrip", "function testResult"))
    listed = _node(stubs + setup + f"hooks.slotsOf = () => [{json.dumps(slot)}];\n"
                   + 'console.log(JSON.stringify([slotStrip({}), slotLines({ name: "P" })]));')
    live = _node(stubs + _cut("setup_static/setup_printer_live_slots.js", "const unitNode", "units.replaceChildren")
                 + f"console.log(JSON.stringify(unitNode({{ slots: [{json.dumps(slot)}] }})));")
    for seen in (phone[0], phone[1], listed[0], listed[1], live):
        text = json.dumps(seen)
        assert "Blue PLA" in text and ("slot_sensor_empty" in text) is said and "common_empty" not in text, text
    for seen in (phone[0], listed[1], live):
        assert "612" in json.dumps(seen)
