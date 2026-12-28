"""MR-AT w3 group B, Recently added: sorting by Filament works (RTA-X0364), Clear filter works (RTA-X0365), and the times are in the
browser's own clock (RTA-X0205). Real Hub page; the one test control is the intake history answer (the test Hub has no records)."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# two intake records, both read with high confidence (so "needs a look" shows none), in two zones; the Zeta one is the newer
HISTORY_ARM = """
const rec = (id, at, vendor, name, spool) => ({ id, at, source: "phone", state: "as_detected", photos: 0, spools: [{ spool_id: spool, vendor, name }],
  confidence: { level: "high", low: [], medium: [], not_rated: [], not_on_label: [] } });
window.__fake["GET /setup/api/intake/history"] = () => ({ json: { keep: 20, photo_bytes: 0, ai: true, records: [
  rec("r1", "2026-12-11T10:00:00-07:00", "Zeta", "Plain", 11), rec("r2", "2026-12-10T10:00:00+05:00", "Alpha", "Plain", 12)] } });
"""

# the page script of the sort and the times: sort by Filament, then read the times the list shows
SORT_DRIVE = """
location.hash = "#recent";
await pageUp();
await until(() => $(".coll--recent .coll__item"), "the list");
const names = () => $$(".coll--recent .coll__item .coll__title").map((a) => a.textContent.trim());
const out = { before: names() };
$('.coll--recent .coll__sort[data-sort="title"]').click();
await sleep(300);
out.sorted = names();
out.times = $$(".coll--recent .coll__cell[data-col=added] .mono").map((s) => s.textContent.trim());
out.expect = ["2026-12-10T10:00:00+05:00", "2026-12-11T10:00:00-07:00"].map((at) => new Date(at).toLocaleString("sv-SE").slice(0, 16));
return out;
"""

# the page script of the filter: "needs a look" shows none of the two records, then Clear filter
CLEAR_DRIVE = """
location.hash = "#recent";
await pageUp();
await until(() => $(".coll--recent .coll__item"), "the list");
$$(".segmented__input").find((i) => i.value === "check").click();
await until(() => $('[data-action="clear-filter"]'), "the empty filtered list");
$('[data-action="clear-filter"]').click();
await sleep(500);
return { after: $$(".coll--recent .coll__item .coll__title").map((a) => a.textContent.trim()), checked: $$('.segmented__input[name="recent-filter"]').filter((i) => i.checked).map((i) => i.value) };
"""


# records as long as a real phone photo's: a long name and what the label left out, which squeeze the other columns
LONG_ARM = """
const rec = (id, name, spool) => ({ id, at: "2026-12-11T10:00:00Z", source: "phone", state: "detected", photos: 0,
  spools: [{ spool_id: spool, vendor: "Kestrel 3D", name }], confidence: { level: "not_rated", low: [], medium: [], not_rated: ["material"], not_on_label: ["price_per_kg"] } });
window.__fake["GET /setup/api/intake/history"] = () => ({ json: { keep: 20, photo_bytes: 0, ai: true, records: [
  rec("r1", "PETG Translucent Teal", 11), rec("r2", "PETG Translucent Clear", 12)] } });
"""

# the page script of the layout: at the normal and at a large text size, the lines each word of the state takes and
# whether the row's last cell (the open arrow) is still on the row of its first (the selection box)
LAYOUT_DRIVE = """
location.hash = "#recent";
await pageUp();
await until(() => $(".coll--recent .coll__item"), "the list");
const measure = () => {
  const state = $('.coll--recent .coll__item [data-col="status"] .status');
  const walk = document.createTreeWalker(state, NodeFilter.SHOW_TEXT), lines = [];
  for (let n = walk.nextNode(); n; n = walk.nextNode()) for (const m of n.data.matchAll(/\\S+/g)) {
    const r = document.createRange();
    r.setStart(n, m.index); r.setEnd(n, m.index + m[0].length);
    lines.push([m[0], new Set([...r.getClientRects()].map((b) => Math.round(b.top))).size]);
  }
  const top = (col) => $(`.coll--recent .coll__item [data-col="${col}"]`).getBoundingClientRect().top;
  return { lines, rows: Math.abs(top("go") - top("select")) };
};
const out = { normal: measure() };
document.documentElement.style.fontSize = "150%";
await sleep(300);
out.large = measure();
return out;
"""


@pytest.mark.parametrize("width", [1280, 900])
def test_the_state_word_is_whole_and_the_row_is_one_line(hub, tmp_path, width):
    out = drive(hub, tmp_path, "w3b_recent_layout", LAYOUT_DRIVE, LONG_ARM, width=width)
    for size, got in out.items():
        assert got["lines"] == [["As", 1], ["detected", 1]], (size, got)
        assert got["rows"] < 2, (size, got)


def test_sorting_by_filament_reorders_the_list(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_recent_sort", SORT_DRIVE, HISTORY_ARM)
    assert out["before"] == ["Zeta Plain", "Alpha Plain"]
    assert out["sorted"] == ["Alpha Plain", "Zeta Plain"], "Sort by Filament did not reorder"


def test_clear_filter_brings_the_list_back(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_recent_clear", CLEAR_DRIVE, HISTORY_ARM)
    assert sorted(out["after"]) == ["Alpha Plain", "Zeta Plain"] and out["checked"] == ["all"], "Clear filter left the list empty"


def test_the_times_are_in_the_browsers_clock(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_recent_time", SORT_DRIVE, HISTORY_ARM)
    assert sorted(out["times"]) == sorted(out["expect"]), "the times are not in the browser's clock"
