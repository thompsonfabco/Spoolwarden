"""A slot the printer says nothing about (present unknown) is shown as not known, never as empty."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden.cli import cmd_printers

SERVER = Path(__file__).resolve().parents[1] / "spoolwarden"    # the product's folder
SILENT = {"label": "T0", "type": "", "color_hex": "", "present": None, "spool": None}    # one extruder, nothing recorded
RECORDED = {**SILENT, "spool": {"name": "Blue PLA"}}    # the same slot with Moonraker's active spool
EMPTY = {**SILENT, "present": False}    # a slot the printer reports empty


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


@pytest.mark.parametrize("path, needle", [
    ("web/static/printers-slots.js", 'x.type || t("common_empty")'),    # the choice list of a load
    ("setup_static/setup_printer_live.js", 'input.material || t("printer_slot_unknown")'),
    ("setup_static/setup_printer_live_slots.js", 'sl.type || t("printer_slot_unknown")'),
])
def test_no_other_list_words_an_unknown_slot_as_something_else(path, needle):
    assert needle not in (SERVER / path).read_text(encoding="utf-8")
