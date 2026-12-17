"""MR-AT w3 group B, layout at small and zoomed sizes: the Console and Workbench top bar keeps one row on a tablet (RTA-X0067), the
Console Spools table fits at 601 to 760 px (RTA-X0068), a 320 x 200 viewport (400 % zoom) has no fixed or sticky bar of its own
over the Spools list (RTA-X0070; rework 1: nor a tab bar, in every look, nor the phone web app's Add bar). Palette pills scroll away in short windows
(RTA-X0071) and stay pinned on taller tablets. Real pages, no test control."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from test_hub_recent import _drive as drive_steps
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


# RTA-X0071: 640 x 400 CSS pixels is a 1280 x 800 window at 200% zoom.
PILLS_DRIVE = """
const nav = await until(() => $(".shell > .nav .nav__item") && $(".shell > .nav"), "the navigation");
const position = look => {
  document.documentElement.dataset.look = look;
  return getComputedStyle(nav).position;
};
const consolePos = position("console"), workbenchPos = position("workbench"), panesPos = position("panes"), palettePos = position("palette");
await sleep(400);
const pills = [...nav.querySelectorAll(".nav__item[href]")];
const unreachable = [];
for (const pill of pills) {
  pill.scrollIntoView({block: "center", behavior: "instant"});
  const rect = pill.getBoundingClientRect();
  const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  if (!pill.contains(hit)) unreachable.push(pill.hash);
}
window.scrollTo({top: document.scrollingElement.scrollHeight, behavior: "instant"});
return { consolePos, workbenchPos, panesPos, palettePos, destinations: pills.map(p => p.hash),
         unreachable, bottom: nav.getBoundingClientRect().bottom };
"""


@pytest.mark.parametrize("width,height", [(640, 400), (601, 480), (768, 481), (640, 800)])
def test_palette_pills_scroll_away_only_in_short_windows(hub, tmp_path, width, height):
    spools = """
await pageUp();
location.hash = "#spools";
await until(() => $(".coll--spools .coll__item"), "the spools");
"""
    out = drive(hub, tmp_path, f"w3b_pills_{width}_{height}", spools + PILLS_DRIVE, width=width, height=height)
    assert out["consolePos"] == out["workbenchPos"] == out["panesPos"] == "sticky", out
    assert "#spools" in out["destinations"] and "#printers" in out["destinations"], out
    if height <= 480:
        assert out["palettePos"] == "static", out
        assert not out["unreachable"], out
        assert out["bottom"] <= 0, out
    else:
        assert out["palettePos"] == "sticky", out
        assert out["bottom"] > 0, out


@pytest.mark.parametrize("served", ["waiting"], indirect=True)
@pytest.mark.parametrize("width,height", [(640, 400), (600, 480), (600, 481)])
def test_web_palette_pills_and_phone_tabs(served, tmp_path, width, height):  # noqa: F811
    out = drive(served, tmp_path, f"w3b_app_pills_{width}_{height}", PILLS_DRIVE, width=width, height=height)
    if width == 600:
        assert out["palettePos"] == out["consolePos"] == ("static" if height <= 480 else "fixed"), out
    else:
        assert out["palettePos"] == "static", out
        assert "#add" in out["destinations"] and not out["unreachable"], out


@pytest.mark.parametrize("width", [640, 1280])
def test_hub_palette_keyboard_and_pointer(hub, width):
    run = drive_steps(hub, "palette_navigation.mjs", {}, "--width", str(width), "--height", "400", "--hash", "#spools")
    assert run.returncode == 0, run.stdout + run.stderr
    print(run.stdout)


@pytest.mark.parametrize("served", ["waiting"], indirect=True)
@pytest.mark.parametrize("width", [640, 1280])
def test_web_palette_keyboard_and_pointer(served, width):  # noqa: F811
    run = drive_steps(served, "palette_navigation.mjs", {}, "--width", str(width), "--height", "400", "--hash", "#add")
    assert run.returncode == 0, run.stdout + run.stderr
    print(run.stdout)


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


# rework 3 (RTA-X0070): the page script of the bars that sat above the tab bar: each bar's bottom offset in px, from elements built
# with the page's own classes and read under its real stylesheets (the jobs strip, the toasts, the Settings Save, the Recently added foot)
OFFSETS_DRIVE = """
await pageUp();
const probe = (html) => { const box = document.createElement("div"); box.innerHTML = html; document.body.append(box); return box; };
probe('<div class="job" id="p-job"></div><div class="settings"><section class="group" data-state="dirty"><div class="group__foot" id="p-save"></div></section></div><div class="recent__foot" id="p-foot"></div>');
SW.toast("probe");
await until(() => $(".toasts"), "the toasts");
const px = (el) => parseFloat(getComputedStyle(el).bottom);
return { job: px($("#p-job")), toasts: px($(".toasts")), save: px($("#p-save")), foot: px($("#p-foot")), tab: Math.round($(".shell > .nav").getBoundingClientRect().height) };
"""


@pytest.mark.parametrize("look", ["console", "palette"])
def test_a_400_percent_zoom_leaves_no_bar_floating_over_a_gone_tab_bar(hub, tmp_path, look):
    script = OFFSETS_DRIVE.replace("await pageUp();", f'await pageUp();\nSW.setLook("{look}");\nawait sleep(400);')
    out = drive(hub, tmp_path, f"w3b_offsets_{look}", script, width=320, height=200)
    for bar in ("job", "save", "foot"):
        assert out[bar] < 20, f"{bar} sits {out[bar]} px above the bottom edge, where the tab bar no longer is: {out}"
    assert out["toasts"] < out["tab"] + 96, f"the toasts keep the tab-bar offset: {out}"      # 96 = the --s7 * 2 gap kept above the bars


@pytest.mark.parametrize("served", ["waiting"], indirect=True)
def test_a_wide_short_window_keeps_the_web_app_add_bar_sticky(served, tmp_path):  # noqa: F811
    out = drive(served, tmp_path, "w3b_web_add_wide", WEB_ADD_DRIVE, width=800, height=450)
    assert out["bar"] == "sticky", "a wide, short window (a laptop at 150 % zoom) lost the sticky Add bar"


# rework 4 (RTA-X0070): the page script of the toast against the bars it must clear: a stuck Settings Save bar and the jobs strip, built
# with the page's own classes; their heights are set from script (the page's policy drops inline style attributes): 64 px for the Save
# bar (one button row), 72 px for the strip (its head and one step line); then the toast's rectangle is read against both
CLEAR_DRIVE = """
await pageUp();
const box = document.createElement("div");
box.innerHTML = '<div class="job" id="p-job"></div><div class="settings"><section class="group" data-state="dirty" id="p-group"><div class="group__foot" id="p-save"></div></section></div>';
document.body.prepend(box);      // at the top of the page, so the 3000 px group holds the viewport and its Save sticks
$("#p-group").style.height = "3000px";
$("#p-group").style.display = "flex"; $("#p-group").style.flexDirection = "column"; $("#p-group").style.justifyContent = "flex-end";
$("#p-save").style.height = "64px";
$("#p-job").style.height = "72px";
window.scrollTo(0, 0);
SW.toast("probe toast");
const t = await until(() => $(".toasts .toast"), "the toast");
await sleep(600);
const r = (el) => { const b = el.getBoundingClientRect(); return [Math.round(b.top), Math.round(b.bottom)]; };
return { toast: r(t), save: r($("#p-save")), job: r($("#p-job")), vh: innerHeight };
"""


@pytest.mark.parametrize("width,height", [(320, 200), (360, 480)])
def test_on_a_short_phone_the_toast_clears_the_save_bar_and_the_jobs_strip(hub, tmp_path, width, height):
    out = drive(hub, tmp_path, f"w3b_clear_{width}", CLEAR_DRIVE, width=width, height=height)
    assert out["save"][1] <= out["vh"] + 1, f"the Save bar is not stuck at the bottom edge: {out}"
    for bar in ("save", "job"):
        assert out["toast"][1] <= out[bar][0], f"the toast overlaps the {bar}: {out}"
