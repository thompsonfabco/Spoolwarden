"""MR-AT-X0222: the Features drawer names what a switch takes along by the features' plain names, not their internal keys
(RTA-X0222). Real Hub page and routes (the Hub's own preview answer, whose sentence names the keys); nothing is armed.
Client part only: the Hub's sentence (modules.change_note) still names keys for the CLI, where they are the command words."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# the page script: presses Turn on of a feature that needs a feature that is off, reads the drawer's sentence
DRIVE = """
location.hash = "#features";
await pageUp();
const name = (n) => { const x = SW.t("features_name_" + n); return x !== "features_name_" + n ? x : S.modules.find((m) => m.name === n).title; };
const off = (n) => { const x = S.modules.find((m) => m.name === n); return !!x && !x.on; };
const m = S.modules.find((x) => !x.on && x.name !== "server" && x.needs.some(off));
if (!m) return { none: true };
const needs = m.needs.filter(off);
const row = await until(() => $(`.coll--features .coll__item[data-key="${m.name}"]`), "the feature row");
row.querySelector("button").click();
const dlg = await until(() => { const d = $("dialog[open].dialog--drawer"); return d && d.querySelector('[data-action="confirm"]') && !/Reading what changes/.test(d.textContent) ? d : null; }, "the drawer's sentence");
return { text: dlg.textContent, raw: needs.join(", "), plain: needs.map(name).join(", "), feature: name(m.name) };
"""


def test_the_drawer_sentence_uses_plain_names(hub, tmp_path):
    out = drive(hub, tmp_path, "x0222", DRIVE)
    assert not out.get("none"), "no feature of the test Hub needs another that is off"
    assert out["plain"] == out["raw"] or f"it needs {out['raw']}," not in out["text"], "the sentence names the internal keys"
    assert T("features_note_on", feature=out["feature"], list=out["plain"]) in out["text"]
