"""MR-AT w3 group B, layout at small and zoomed sizes: the Console and Workbench top bar keeps one row on a tablet (RTA-X0067), the
Console Spools table fits at 601 to 760 px (RTA-X0068), a 320 x 200 viewport (400 % zoom) has no fixed or sticky bar of its own
over the Spools list (RTA-X0070), and the Palette look's pills do not stay stuck over the page on a tablet (RTA-X0071). Real Hub page, no test control."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the page script of the top bar case: the height of the top bar in the look
BAR_DRIVE = """
await pageUp();
SW.setLook("__LOOK__");
await sleep(400);
const bar = $(".topbar");
return { height: Math.round(bar.getBoundingClientRect().height), page: [document.scrollingElement.scrollWidth, document.scrollingElement.clientWidth] };
"""

# the page script of the table case: the page's width, the table's width and the name column's width
TABLE_DRIVE = """
await pageUp();
location.hash = "#spools";
await until(() => $(".coll--spools .coll__item"), "the spools");
await sleep(600);
const doc = document.scrollingElement, table = $(".coll--spools"), title = $(".coll--spools .coll__item .coll__cell[data-col=title]");
return { page: [doc.scrollWidth, doc.clientWidth], table: [table.scrollWidth, table.clientWidth], title: Math.round(title.getBoundingClientRect().width) };
"""

# the page script of the zoom case: a spool is picked (the selection bar shows), then the bars' own positions
ZOOM_DRIVE = """
await pageUp();
location.hash = "#spools";
await until(() => $(".coll--spools .spools-pick"), "the spools");
$(".coll--spools .spools-pick").click();
await until(() => !$(".spools-selbar").hidden, "the selection bar");
return { selbar: getComputedStyle($(".spools-selbar")).position, topbar: getComputedStyle($(".topbar")).position, innerHeight };
"""

# the page script of the pills case: the position of the navigation pills
PILLS_DRIVE = """
await pageUp();
SW.setLook("palette");
await sleep(400);
const nav = $(".shell > .nav");
return { position: getComputedStyle(nav).position, height: Math.round(nav.getBoundingClientRect().height) };
"""

@pytest.mark.parametrize("look,width", [("console", 601), ("workbench", 700)])
def test_the_top_bar_keeps_one_row_on_a_tablet(hub, tmp_path, look, width):
    out = drive(hub, tmp_path, f"w3b_bar_{look}", BAR_DRIVE.replace("__LOOK__", look), width=width)
    assert out["height"] <= 80, f"the top bar wrapped to {out['height']} px (Palette and Panes keep it at 69)"


@pytest.mark.parametrize("width", [601, 650])
def test_the_console_spools_table_fits_a_tablet(hub, tmp_path, width):
    out = drive(hub, tmp_path, f"w3b_table_{width}", TABLE_DRIVE, width=width)
    assert out["page"][0] <= out["page"][1], "the page scrolls sideways"
    assert out["table"][0] <= out["table"][1], "the table scrolls sideways inside its frame"
    assert out["title"] >= 96, f"the spool's name has {out['title']} px"


def test_a_400_percent_zoom_has_no_fixed_bar_over_the_spools(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_zoom", ZOOM_DRIVE, width=320, height=200)
    assert out["selbar"] != "fixed", "the selection bar is fixed over a 200 px high list"
    assert out["topbar"] != "sticky", "the top bar is stuck over a 200 px high page"


def test_the_palette_pills_are_not_stuck_on_a_tablet(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_pills", PILLS_DRIVE, width=601, height=400)
    assert out["position"] != "sticky", f"the pills ({out['height']} px high) stay over the page"

