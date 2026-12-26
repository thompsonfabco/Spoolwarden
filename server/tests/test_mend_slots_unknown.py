"""A slot the printer says nothing about (present unknown) is shown as not known, never as empty."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import klipper_cli, output
from spoolwarden.bridge import status
from spoolwarden.cli import cmd_printers

SERVER = Path(__file__).resolve().parents[1] / "spoolwarden"    # the product's folder
SILENT = {"label": "T0", "type": "", "color_hex": "", "present": None, "spool": None}    # one extruder, nothing recorded
RECORDED = {**SILENT, "spool": {"name": "Blue PLA"}}    # the same slot with Moonraker's active spool
EMPTY = {**SILENT, "present": False}    # a slot the printer reports empty
UNTYPED = {**SILENT, "present": True}    # a slot the printer reports filled, with no material
# a P1S with A1 loaded, three empty trays and an empty external holder, as the printer sends it
REPORT = {"ams": {"tray_exist_bits": "1", "ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF"},
                                               {"id": "1"}, {"id": "2"}, {"id": "3"}]}]},
          "vt_tray": {"id": "254", "tray_type": "", "tray_color": "00000000"}}


def _node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, encoding="utf-8", check=True).stdout)


def _cut(path: str, start: str, end: str) -> str:
    text = (SERVER / path).read_text(encoding="utf-8")
    return text[text.index(start):text.index(end)].replace("export ", "")


def test_cli_says_unknown_not_empty():
    rows = cmd_printers._slot_rows([{"slots": [SILENT, EMPTY]}])
    assert [row[1] for row in rows] == ["unknown", "empty"]


def test_setup_page_says_not_known_and_counts_a_recorded_spool():
    code = (_cut("setup_static/setup_printers_actions.js", "export const hexOf", "export function stateWord")
            + _cut("setup_static/setup_printers_actions.js", "export function slotStrip", "function testResult"))
    out = _node(f"""
const E = (tag, ...rest) => rest, X = E;
const SW = {{ t: (key, vars) => key + JSON.stringify(vars || {{}}), swatch: (hex, o) => ({{ drawnEmpty: o.empty }}) }};
let slots;
const hooks = {{ slotsOf: () => slots }}, stateWord = () => "connected";
{code}
const shown = (list) => {{ slots = list; return JSON.stringify([slotStrip({{}}), slotLines({{ name: "P" }})]); }};
console.log(JSON.stringify([shown([{json.dumps(SILENT)}]), shown([{json.dumps(RECORDED)}]), shown([{json.dumps(EMPTY)}])]));
""")
    silent, recorded, empty = out
    assert "slot_count_unknown" in silent and "printers_slot_sr_unknown" in silent and '"slot_unknown{}"' in silent
    assert "common_empty" not in silent and '"drawnEmpty":true' not in silent
    assert 'slot_count{\\"loaded\\":1' in recorded and "Blue PLA" in recorded and "common_empty" not in recorded
    assert "common_empty" in empty and "unknown" not in empty.replace('\\"unknown\\":0', "")


def test_phone_page_says_not_known_and_counts_it_apart():
    code = (_cut("web/static/printers-helpers.js", "export const slotsOf", "export function sheetAsk"))
    out = _node(f"""
const h = (tag, attrs, ...rest) => rest, HEX = /^[0-9A-Fa-f]{{6}}$/;
const t = (key, vars) => key + JSON.stringify(vars || {{}}), SW = {{ swatch: () => null }};
{code}
const slot = {json.dumps(SILENT)};
console.log(JSON.stringify([slotName(slot), slotSr(slot), JSON.stringify(slotStrip({{ ams: [{{ slots: [slot] }}] }}))]));
""")
    assert out[0].startswith("slot_unknown") and out[1].startswith("printers_slot_sr_unknown")
    assert "slot_count_unknown" in out[2] and "printers_slots_loaded_of" not in out[2]


def test_an_empty_external_holder_has_no_colour_and_is_not_counted_as_loaded():
    units = status.summarize(REPORT, [], model="P1S")["ams"]
    slots = [slot for unit in units for slot in unit["slots"]]
    assert (slots[-1]["label"], slots[-1]["present"], slots[-1]["color_hex"]) == ("Ext", None, "")
    setup = (_cut("setup_static/setup_printers_actions.js", "export const hexOf", "export function stateWord")
             + _cut("setup_static/setup_printers_actions.js", "export function slotStrip", "export function slotLines"))
    phone = _cut("web/static/printers-helpers.js", "export const slotsOf", "export function sheetAsk")
    head = f"""const E = (tag, ...rest) => rest, h = E, HEX = /^[0-9A-Fa-f]{{6}}$/;
const t = (key, vars) => key + JSON.stringify(vars || {{}}), SW = {{ t, swatch: () => null }};
const slots = {json.dumps(slots)};"""
    for code, call in ((setup, "slotStrip({})"), (phone, f"slotStrip({{ ams: {json.dumps(units)} }})")):
        hooks = 'const hooks = { slotsOf: () => slots }, stateWord = () => "connected";' if code == setup else ""
        shown = _node(f"{head}\n{hooks}\n{code}\nconsole.log(JSON.stringify(JSON.stringify({call})));")
        assert 'slot_count_unknown{\\"loaded\\":1,\\"total\\":5,\\"unknown\\":1}' in shown
        assert 'printers_slot_sr_unknown{\\"slot\\":\\"Ext\\"}' in shown and "#000000" not in shown


def test_cli_watch_says_unknown_not_empty():
    output.reset()
    output.configure(plain=True)
    slots = [{**SILENT, "label": "T0"}, {**EMPTY, "label": "T1"}, {"label": "T2"}]
    lines = klipper_cli._snapshot({"status": {"state": "idle", "ams": [{"slots": slots}]}})
    assert [line for line in lines if line.startswith("Filament:")] == ["Filament: unknown", "Filament: empty",
                                                                      "Filament: unknown"]


SLOTS = [SILENT, EMPTY, UNTYPED]    # the three kinds of slot with nothing recorded and no material
WORDS = ["slot_unknown", "common_empty", "printer_slot_unknown"]    # the catalogue key each one is worded with
# the page's stand-ins: an element is the list of its children, a text is its catalogue key
STUBS = """const t = (key) => key, E = (tag, attrs, ...kids) => kids;
const SW = { t, swatch: () => null, disable: () => {}, result: () => {}, btn: () => ({ dataset: {} }) };
const words = (node) => (JSON.stringify(node).match(/"(slot_unknown|common_empty|printer_slot_unknown)"/g) || []).map((w) => w.slice(1, -1));
"""


def test_a_load_choice_list_on_the_phone_page_says_not_known():
    code = _cut("web/static/printers-slots.js", "  function pickTarget() {", "  const row = (s) =>")
    out = _node(f"""{STUBS}
const slotsOf = () => {json.dumps(SLOTS)}, autoOk = () => false, where = {{ replaceChildren: () => {{}} }};
let target = null, shown;
SW.segmented = (o) => {{ shown = o.options; return {{ addEventListener: () => {{}} }}; }};
const h = E, ctx = {{ nameOf: () => "P" }}, g = {{}};
{code}
pickTarget();
console.log(JSON.stringify(shown.map((o) => o.label.split(" · ")[1])));
""")
    assert out == WORDS


def test_the_extra_inputs_of_the_live_setup_page_say_not_known():
    code = _cut("setup_static/setup_printer_live.js", "      const inputs = up()", "      slotGroup.hidden =")
    out = _node(f"""{STUBS}
const plE = E, up = () => true, s = {{ slots: {json.dumps(SLOTS)} }};
let shown;
const units = {{ replaceChildren: (...rows) => {{ shown = rows; }} }};
{code}
console.log(JSON.stringify(words(shown)));
""")
    assert out == WORDS


def test_the_slots_and_load_choices_of_the_live_setup_page_say_not_known():
    path = "setup_static/setup_printer_live_slots.js"
    code = (_cut(path, "const plhexOf", "const spoolName") + _cut(path, "  function paintSlots()", "  const allSlots"))
    choices = _cut(path, "    const buildChoices = () => {", "    const chooseSpool")
    out = _node(f"""{STUBS}
const plE = E, hx = E, up = () => true, lineOf = () => null, printerName = () => "P", spoolName = () => "";
const slots = {json.dumps(SLOTS)}.map((s, i) => ({{ ...s, label: "T" + i }}));
const S = {{ live: {{ status: {{ ams: [{{ slots }}] }} }}, sig: {{}} }}, document = {{ activeElement: null }};
let painted, listed;
const units = {{ contains: () => false, replaceChildren: (...rows) => {{ painted = rows; }} }};
const allSlots = () => slots, canAuto = () => false, errLine = null;
const slotList = {{ replaceChildren: (...rows) => {{ listed = rows; }} }};
{code}
{choices}
paintSlots();
buildChoices();
console.log(JSON.stringify([words(painted), words(listed)]));
""")
    assert out == [WORDS, WORDS]
