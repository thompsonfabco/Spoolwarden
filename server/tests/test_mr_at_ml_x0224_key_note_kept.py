"""MR-AT-ML-X0224: the Features drawer keeps the Hub's note that no Anthropic API key is set when the switch also takes
another feature along (RTA-X0224). Turning on Order history takes Label Reader: Cloud with it; the page said the
taken-along sentence in plain names and dropped every other note of the Hub's preview, the missing-key note included.
Real Hub page and routes (the Hub's own preview answer); nothing is armed or applied."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

NOTE = "No Anthropic API key is set"  # the start of the Hub's missing-key note
RAW = "Turned on orders; it needs ai_intake"  # the Hub's own taken-along sentence, which names the internal keys

# the page script: presses Turn on of Order history (which needs Cloud) and reads the drawer
DRIVE = """
location.hash = "#features";
await pageUp();
const name = (n) => { const x = SW.t("features_name_" + n); return x !== "features_name_" + n ? x : S.modules.find((m) => m.name === n).title; };
const mod = (n) => S.modules.find((m) => m.name === n);
if (!mod("orders") || mod("orders").on || !mod("ai_intake") || mod("ai_intake").on) return { none: true };
const row = await until(() => $('.coll--features .coll__item[data-key="orders"]'), "the Order history row");
row.querySelector("button").click();
const dlg = await until(() => { const d = $("dialog[open].dialog--drawer"); return d && d.querySelector('[data-action="confirm"]') && !/Reading what changes/.test(d.textContent) ? d : null; }, "the drawer's notes");
const body = $(".features__after", dlg).closest("p").parentElement;
const notes = [...body.children].filter((e) => e.matches("p.muted:not([data-kept]):not(.features__lead)")).map((e) => e.textContent);
return { text: dlg.textContent, notes, feature: name("orders"), taken: name("ai_intake") };
"""


def test_the_missing_key_note_stays_when_cloud_is_taken_along(hub, tmp_path):
    out = drive(hub, tmp_path, "mlx0224", DRIVE)
    assert not out.get("none"), "the test Hub has Order history or Cloud on already"
    notes = out["notes"]
    # exactly two notes, in this order: the taken-along sentence in plain names, then the Hub's missing-key note
    assert len(notes) == 2, notes
    assert notes[0] == T("features_note_on", feature=out["feature"], list=out["taken"]), notes
    assert notes[1].startswith(NOTE), notes
    assert RAW not in out["text"], "the Hub's sentence with the internal keys is shown too"
