"""MR-AT w3 group B, the Hub Spools list: the footer no longer reads "null" (RTA-X0204), a link to one spool opens its detail in a look
whose detail is a sheet (RTA-X0065), two spools of one name tell their row controls apart (RTA-X0210). Real Hub page; the one test
control is the spools answer, with the real spool copied once so two rows have one name."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the real spools answer with its first spool copied under the next number (the test Hub has one spool)
TWINS = 'window.__patch["GET /setup/api/spools"] = (j) => ({ ...j, spools: [...j.spools, ...j.spools.slice(0, 1).map((s) => ({ ...s, id: s.id + 100 }))], total: j.spools.length + 1 });'

# the page script of the footer case: the list's own footer, after the page drew it
FOOT_DRIVE = """
await pageUp();
location.hash = "#spools";
const foot = await until(() => $(".spools-foot .spools-shown") && $(".spools-foot"), "the footer");
return { text: foot.textContent, more: $$("button", foot).length };
"""

# the page script of the link case (the Palette look is chosen in the browser): that look opens a row in a sheet, so the page's own link must open that sheet
LINK_DRIVE = """
await pageUp();
await until(() => $(".coll--spools .coll__item"), "the spools");
await sleep(1500);
const row = $(".coll--spools .coll__item");
const sheet = $("dialog[open]");
return { expanded: $(".coll__expand", row).getAttribute("aria-expanded"), sheet: !!sheet && sheet.textContent.includes("Polymaker"), hash: location.hash };
"""

# the page script of the names case: the accessible names of the row controls
NAMES_DRIVE = """
await pageUp();
location.hash = "#spools";
await until(() => $$(".coll--spools .coll__item").length >= 2, "two rows");
const names = (sel) => $$(".coll--spools .coll__item").map((r) => { const b = $(sel, r); return b ? (b.getAttribute("aria-label") || b.textContent).trim() : null; });
const picks = $$(".coll--spools .coll__item").map((r) => $(".check__label", r).textContent.trim());
return { details: names(".coll__expand"), picks };
"""


def test_the_footer_does_not_read_null(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_foot", FOOT_DRIVE)
    assert "null" not in out["text"], "the footer shows the literal text null where the Show more button is not drawn"
    assert out["more"] == 0


def test_a_link_to_one_spool_opens_its_detail_in_a_sheet_look(hub, tmp_path):
    out = drive(hub + "#spools/1", tmp_path, "w3b_link", LINK_DRIVE, 'localStorage.setItem("spoolwarden.look", "palette");')      # the look the person chose, kept in the browser
    assert out["expanded"] == "true" and out["sheet"] is True, "the link names a spool and the Palette look shows no detail"


def test_two_spools_of_one_name_have_distinct_control_names(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_names", NAMES_DRIVE, TWINS)
    assert len(out["details"]) == 2 and len(set(out["details"])) == 2, out["details"]
    assert len(set(out["picks"])) == 2, out["picks"]
