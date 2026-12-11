"""MR-AT w3 group B, layout at small and zoomed sizes: the Console and Workbench top bar keeps one row on a tablet (RTA-X0067), the
Console Spools table fits at 601 to 760 px (RTA-X0068), a 320 x 200 viewport (400 % zoom) has no fixed or sticky bar of its own
over the Spools list (RTA-X0070; rework 1: nor a tab bar, in every look, nor the phone web app's Add bar). The Palette pills case
(RTA-X0071) was taken out in rework 1: the pinned Palette design (test_hub_palette.py) keeps them sticky; DEFER. Real pages, no test control."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from test_web_app_audit import served  # noqa: F401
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


# rework 1 (RTA-X0070): the page script of the tab bar case: the bar's position and where it sits against the main column
TAB_DRIVE = """
await pageUp();
SW.setLook("__LOOK__");
await sleep(400);
const nav = $(".shell > .nav"), main = $(".shell__main");
return { position: getComputedStyle(nav).position, navTop: Math.round(nav.getBoundingClientRect().top + scrollY),
         mainBottom: Math.round(main.getBoundingClientRect().bottom + scrollY), page: [document.scrollingElement.scrollWidth, document.scrollingElement.clientWidth] };
"""

# rework 1 (RTA-X0070): the page script of the phone web app's Add screen: the Add action bar's and the tab bar's positions
WEB_ADD_DRIVE = """
location.hash = "#add";
await until(() => $(".add__bar") && $(".shell > .nav"), "the Add screen");
await sleep(500);
return { bar: getComputedStyle($(".add__bar")).position, nav: getComputedStyle($(".shell > .nav")).position };
"""


@pytest.mark.parametrize("look", ["console", "workbench", "palette", "panes"])
def test_a_400_percent_zoom_puts_the_tab_bar_at_the_end_of_the_page(hub, tmp_path, look):
    out = drive(hub, tmp_path, f"w3b_tab_{look}", TAB_DRIVE.replace("__LOOK__", look), width=320, height=200)
    assert out["position"] not in ("fixed", "sticky"), f"the tab bar ({out['position']}) covers a 200 px high page"
    if look != "panes":      # Panes draws its navigation as the page's own list (static, in the main area) on a phone
        assert out["navTop"] >= out["mainBottom"] - 1, out
    assert out["page"][0] <= out["page"][1], "the page scrolls sideways"


@pytest.mark.parametrize("served", ["waiting"], indirect=True)
def test_a_400_percent_zoom_lets_the_web_app_add_bar_scroll(served, tmp_path):  # noqa: F811
    out = drive(served, tmp_path, "w3b_web_add", WEB_ADD_DRIVE, width=320, height=200)
    assert out["bar"] not in ("fixed", "sticky"), "the Add action bar is stuck over a 200 px high form"
    assert out["nav"] not in ("fixed", "sticky"), "the tab bar covers a 200 px high form"
