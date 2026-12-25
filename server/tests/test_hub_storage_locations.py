"""Settings > Storage locations on the Hub page, in a real headless browser: the list of
locations in fill order with Add, Edit, Move up and down, Make default overflow, Sealed spools go here and Remove, the
"Where a new spool goes" panel built from the unsaved list, one Save with the dirty mark, the field and dialog texts
and the list readable in all four looks at 1280, 1776, 1024, 768 and 390 px (no summary squeezed to a sliver or
wrapped past two lines, no sideways scrolling: the lesson of the Panes summary-width finding). The page runs against the Hub's
real routes and storage.xml with spools in the fake Spoolman. The same skip rules as the page audit:
no Node 22 or no browser is a skip (a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import json

import httpx
import pytest

from spoolwarden import storage
from spoolwarden.spoolman import SpoolmanError
from spoolwarden.storage import ANY, CONTAINERS, MATERIALS, Location, Storage
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, T, hub  # noqa: F401
from test_hub_settings import PRELUDE

# the stub's list (setup_storage.js stStubInit), in fill order; the set of containers is a PREFIXED one: its name is not its prefix
# ("Storage box "), and its containers ("Storage box 01" to "Storage box 12") are named by the data, never by the page
START = ["Sealed stock", "Rack 1", "Rack 2", "Storage box (containers)", "Overflow", "Dry shelf"]

HELPERS = r"""
const rowEls = () => [...document.querySelectorAll("#set-storage .coll--storage > .coll__item[data-id]:not([data-id=new])")];
const names = () => rowEls().map((r) => text($(".storage__name", r)));
const rowOf = (name) => rowEls().find((r) => text($(".storage__name", r)) === name);
const panel = () => [...document.querySelectorAll("#set-storage .storage__places li")].map(text);
const badges = (name) => [...rowOf(name).querySelectorAll(".storage__badges .status")].map(text);
const cells = (name) => ({ full: text($('[data-col="full"] .storage__text', rowOf(name))), takes: text($('[data-col="takes"] .storage__text', rowOf(name))), type: text($(".storage__type", rowOf(name))) });
const form = () => $(".storage__form");
const fieldOf = (f, name) => f.elements[name].closest(".field");
const err = (f, name) => { const e = $(".field__error", fieldOf(f, name)); return e && !e.hidden ? text(e) : null; };
const setField = (f, name, value) => { const c = f.elements[name]; c.value = value; c.dispatchEvent(new Event("input", { bubbles: true })); c.dispatchEvent(new Event("change", { bubbles: true })); };
const pick = (f, name, value) => f.querySelector(`input[name="${name}"][value="${value}"]`).click();
const submit = async (f) => { f.requestSubmit(); await sleep(150); };
const openEdit = async (name) => { $(".btn:not(.btn--icon)", rowOf(name)).click(); await until(() => form(), "the editor"); await sleep(150); return form(); };
const openAdd = async () => { $("#set-storage .storage__bar .btn--primary").click(); await until(() => form(), "the editor"); await sleep(150); return form(); };
const menuItem = async (name, label) => {
  $('[aria-haspopup="menu"]', rowOf(name)).click();
  const item = await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === label), "the menu item " + label);
  item.click();
  await sleep(150);
};
const menuLabels = async (name) => {
  $('[aria-haspopup="menu"]', rowOf(name)).click();
  await until(() => $(".menu__item"), "the menu");
  const out = [...document.querySelectorAll(".menu__item")].map(text);
  $('[aria-haspopup="menu"]', rowOf(name)).click();
  await sleep(100);
  return out;
};
const moveBtn = (name, dir) => $(`[aria-label="Move ${name} ${dir}"]`);
const dirty = () => ({ form: $("#set-storage").dataset.state || null, link: shown($('.subnav__link[data-id="storage"] .subnav__dirty')), foot: shown($("#set-storage .group__dirty")) });
const settled = () => sleep(700);                         // long enough for a quiet read that may replace the list
// the panel and the notices show the unsaved list once the Hub has answered the preview of exactly that list
const readApi = globalThis.api;
let previewOf = null;                                    // the list of the last answered preview, as the page sent it
globalThis.api = async (...a) => { const r = await readApi(...a); if (a[0] === "settings/storage/preview") previewOf = JSON.stringify(a[1].locations); return r; };
const previewed = () => until(() => previewOf === $('#set-storage input[name="locations"]').value, "the preview of the unsaved list");
const ready = async () => {
  await loaded();
  location.hash = "#settings/storage";
  await until(() => rowEls().length, "the locations");
  await sleep(200);
};
"""


@pytest.fixture(autouse=True)
def stock(hub_app, spoolman_url):  # noqa: F811
    """The Hub's real storage list (storage.xml) and spools in the fake Spoolman: the page reads and saves through the real routes.
    The set of containers is a PREFIXED one (its name is not its prefix) and the list is flagged as converted."""
    storage.save(Storage([
        Location("Sealed stock", sealed=True),
        Location("Rack 1", limit=20, fill=MATERIALS, materials=["PLA"]),
        Location("Rack 2", fill=MATERIALS, materials=["PETG", "ABS"]),
        Location("Storage box (containers)", CONTAINERS, count=12, prefix="Storage box ", fill=ANY),
        Location("Overflow", overflow=True, default_overflow=True),
        Location("Dry shelf", limit=10, overflow=True)], converted=True))
    places = ["Sealed stock"] * 4 + ["Rack 1"] * 17 + ["Rack 2"] * 7 + [f"Storage box {n:02d}" for n in (1, 2, 3, 4, 5, 6, 7, 11, 12)] + ["Overflow"] * 2
    with httpx.Client() as c:
        filament = c.get(spoolman_url + "/api/v1/filament").json()[0]["id"]        # the spool of the audit data is the 18th at Rack 1
        for place in places:
            c.post(spoolman_url + "/api/v1/spool", json={"filament_id": filament, "location": place, "remaining_weight": 500}).raise_for_status()


def _drive_storage(hub, tmp_path, body, width=1280, look="console"):
    script = PRELUDE + HELPERS + f'document.documentElement.setAttribute("data-look", "{look}");\nawait ready();\nconst out = {{}};\n' + body + "\nreturn out;\n"
    return _drive(hub, tmp_path, script, width=width)


def test_the_group_lists_the_locations_in_fill_order_with_how_full_what_they_take_and_the_marks(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
out.names = names();
out.summary = text($('.settings__row[data-id="storage"] .settings__state'));
out.desc = text($("#set-storage .group__desc"));
out.heading = text($("#set-storage .storage__bar .settings__heading"));
out.add = text($("#set-storage .storage__bar .btn--primary"));
out.cells = Object.fromEntries(names().map((n) => [n, cells(n)]));
out.badges = Object.fromEntries(names().map((n) => [n, badges(n)]));
out.position = rowEls().map((r) => text($(".storage__pos", r)));
out.edit = rowEls().map((r) => $(".btn:not(.btn--icon)", r).getAttribute("aria-label"));
out.up = rowEls().map((r) => $(".storage__move--up", r).getAttribute("aria-label"));
out.down = rowEls().map((r) => $(".storage__move--down", r).getAttribute("aria-label"));
out.disabled = rowEls().map((r) => [$(".storage__move--up", r).getAttribute("aria-disabled"), $(".storage__move--down", r).getAttribute("aria-disabled")]);
out.panel = panel();
out.notice = { shown: shown($("#set-storage .banner[data-notice=\"default_overflow_no_limit\"]")), text: text($("#set-storage .banner[data-notice=\"default_overflow_no_limit\"]")) };
out.converted = !!$("#set-storage .banner--info");
out.panelTitle = text($("#set-storage .storage__panel .settings__heading"));
out.save = text($("#set-storage [type=submit]"));
out.dirty = dirty();
""")
    assert page["names"] == START and page["summary"] == T("settings_state_storage", count=6)
    assert page["desc"] == T("settings_storage_desc") and page["heading"] == T("settings_storage_locations") and page["add"] == T("storage_add_location")
    bulk, containers = T("storage_type_bulk"), T("storage_type_containers")
    assert page["cells"] == {
        "Sealed stock": {"full": T("storage_used_plain", count=4), "takes": T("storage_takes_none"), "type": bulk},
        "Rack 1": {"full": "18 of 20 spools", "takes": "PLA", "type": bulk},
        "Rack 2": {"full": "7 spools", "takes": "PETG, ABS", "type": bulk},
        "Storage box (containers)": {"full": "9 of 12 containers used", "takes": T("storage_fill_any"), "type": containers},
        "Overflow": {"full": "2 spools", "takes": T("storage_takes_none"), "type": bulk},
        "Dry shelf": {"full": "0 of 10 spools", "takes": T("storage_takes_none"), "type": bulk},
    }
    over, default, sealed = T("storage_badge_overflow"), T("storage_badge_default_overflow"), T("storage_badge_sealed")
    assert page["badges"] == {"Sealed stock": [sealed], "Rack 1": [], "Rack 2": [], "Storage box (containers)": [], "Overflow": [over, default], "Dry shelf": [over]}
    assert page["position"] == ["1", "2", "3", "4", "5", "6"]
    assert page["edit"] == [T("settings_storage_edit_name", name=n) for n in START]
    assert page["up"] == [T("storage_move_up", name=n) for n in START] and page["down"] == [T("storage_move_down", name=n) for n in START]
    assert page["disabled"] == [["true", "false"]] + [["false", "false"]] * 4 + [["false", "true"]]
    # the panel: one line per material named in the list, then everything else
    assert page["panelTitle"] == T("storage_panel_title")
    assert page["panel"] == ["PLA: Rack 1, then Overflow, then Dry shelf", "PETG: Rack 2, then Overflow, then Dry shelf", "ABS: Rack 2, then Overflow, then Dry shelf",
                             "Everything else: Storage box (containers), then Overflow, then Dry shelf"]
    # two overflow places and no limit on the default: the notice says the other one is never reached
    assert page["notice"] == {"shown": True, "text": T("storage_notice_default_overflow_no_limit")} and page["converted"] is True
    assert page["save"] == T("settings_storage_save") and page["dirty"] == {"form": None, "link": False, "foot": False}


def test_the_group_lists_the_locations_with_the_counts_unknown_when_spoolman_does_not_answer(hub, monkeypatch, tmp_path):
    class Down:
        def get(self, path):
            raise SpoolmanError("spoolman_unreachable", status=None)
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.Spoolman", lambda url: Down())
    page = _drive_storage(hub, tmp_path, r"""
out.names = names();
out.cells = Object.fromEntries(names().map((n) => [n, cells(n).full]));
out.title = text($('[data-col="full"] .storage__text', rowOf("Rack 1"))) && $('[data-col="full"] .storage__text', rowOf("Rack 1")).title;
""")
    assert page["names"] == START
    assert page["cells"] == {n: T("common_unknown") for n in START}
    assert page["title"] == T("common_spoolman_unreachable")


def test_add_and_edit_open_the_detail_region_and_check_each_field_with_the_texts_of_the_catalogue(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
// Add: a form that starts on Bulk storage, and says what is wrong at the field
let f = await openAdd();
out.addTitle = text($(".detail__title", f)); out.addButton = text($("[type=submit]", f)); out.typeStart = f.elements.type.value;
out.legends = [...f.querySelectorAll("legend, .field__label")].map((e) => text(e).replace(" (optional)", "")).filter(Boolean);
out.hints = [...f.querySelectorAll(".field__hint, .check__desc")].filter(shown).map(text);
out.limitHidden = [fieldOf(f, "limit").hidden, fieldOf(f, "count").hidden, fieldOf(f, "materials").hidden];
await submit(f);
out.errName = err(f, "name");
setField(f, "name", "rack 1");                                   // case ignored
await submit(f);
out.errTaken = err(f, "name");
setField(f, "name", "Dry box"); setField(f, "limit", "0");
await submit(f);
out.errLimit = err(f, "limit");
setField(f, "limit", "12x");
await submit(f);
out.errLimit2 = err(f, "limit");
setField(f, "limit", "");
pick(f, "fill", "materials");
out.materialsShown = !fieldOf(f, "materials").hidden;
await submit(f);
out.errMaterials = err(f, "materials");
pick(f, "type", "containers");
out.containersShown = [fieldOf(f, "limit").hidden, !fieldOf(f, "count").hidden];
out.typeHint = text($(".storage__typehint", f));
await submit(f);
out.errCount = err(f, "count");
setField(f, "count", "1000");
await submit(f);
out.errCount2 = err(f, "count");
// a valid one: three materials with a variant and a duplicate, then it is the last row, with the focus on its Edit
pick(f, "type", "bulk");
setField(f, "limit", "5"); setField(f, "materials", "PETG, pla+ , PETG");
// R79 C2: ticking overflow while "Any material" is chosen moves to "Nothing"; "Any material" is then off and says why
pick(f, "fill", "any");
$("input[name=overflow]", f).click();
out.anyToNone = { fill: f.elements.fill.value, disabled: f.querySelector('input[name="fill"][value="any"]').disabled, hint: shown($(".storage__anyhint", f)) && text($(".storage__anyhint", f)) };
$("input[name=overflow]", f).click();
out.anyBack = { disabled: f.querySelector('input[name="fill"][value="any"]').disabled, fill: f.elements.fill.value, hint: shown($(".storage__anyhint", f)) };
pick(f, "fill", "materials");
$("input[name=overflow]", f).click();
await submit(f);
await until(() => !form(), "the editor to close");
out.afterAdd = names();
out.dryBox = { ...cells("Dry box"), badges: badges("Dry box"), takes: undefined };
out.dryBoxTakes = cells("Dry box").takes;
out.focus = document.activeElement.getAttribute("aria-label");
out.dirtyAfterAdd = dirty();
await previewed();
out.panelAfterAdd = panel();
out.summary = text($('.settings__row[data-id="storage"] .settings__state'));

// Edit: a location with spools keeps its type; a rename keeps its place; fewer containers than numbers in use is refused
f = await openEdit("Rack 2");
out.editTitle = text($(".detail__title", f)); out.editButton = text($("[type=submit]", f));
out.typeFixed = [...f.querySelectorAll('input[name="type"]')].map((i) => i.disabled);
out.typeFixedHint = [...f.querySelectorAll(".storage__fixed")].map(text);
setField(f, "name", "Rack two");
await submit(f);
await until(() => !form(), "the editor to close");
out.afterRename = names();
f = await openEdit("Storage box (containers)");
out.containersTitle = text($(".detail__title", f));
setField(f, "count", "10");
await submit(f);
out.errInUse = err(f, "count");
setField(f, "count", "13");
await submit(f);
await until(() => !form(), "the editor to close");
out.boxFull = cells("Storage box (containers)").full;
// the default overflow cannot be switched off; a plain one can; a limit on it is allowed (R79 C1) and ends the notice
f = await openEdit("Overflow");
out.defaultLimitShown = !fieldOf(f, "limit").hidden;
$("input[name=overflow]", f).click();
await submit(f);
out.errDefault = err(f, "overflow");
$("input[name=overflow]", f).click();
setField(f, "limit", "30");
await submit(f);
await until(() => !form(), "the editor to close");
await previewed();
out.noticeAfter = shown($("#set-storage .banner[data-notice=\"default_overflow_no_limit\"]"));
""")
    assert page["addTitle"] == T("storage_add_location") and page["addButton"] == T("storage_add_submit") and page["typeStart"] == "bulk"
    for word in ("storage_field_name", "storage_field_type", "storage_field_limit", "storage_field_fill"):
        assert T(word) in page["legends"], (word, page["legends"])
    assert T("storage_type_bulk_hint") in page["hints"] and T("storage_field_limit_hint") in page["hints"] and T("storage_field_overflow_hint") in page["hints"]
    assert page["limitHidden"] == [False, True, True]
    assert page["errName"] == T("storage_error_name") and page["errTaken"] == T("storage_error_name_taken", name="rack 1")
    assert page["errLimit"] == page["errLimit2"] == T("storage_error_whole") == "Enter a whole number, 1 or more."
    assert page["materialsShown"] and page["errMaterials"] == T("storage_error_materials") == "Enter at least one material, e.g. PLA."
    assert page["containersShown"] == [True, True] and page["typeHint"] == T("storage_type_containers_hint").replace("{product}", "Spoolwarden")
    assert page["errCount"] == page["errCount2"] == T("storage_error_whole")
    assert page["afterAdd"] == START + ["Dry box"] and page["dryBoxTakes"] == "PETG, pla+"
    assert page["dryBox"]["full"] == "0 of 5 spools" and page["dryBox"]["badges"] == [T("storage_badge_overflow")]
    assert page["focus"] == T("settings_storage_edit_name", name="Dry box")
    assert page["dirtyAfterAdd"] == {"form": "dirty", "link": True, "foot": True} and page["summary"] == T("settings_state_storage", count=6)     # the summary is the saved list's
    assert page["panelAfterAdd"][-1] == "Everything else: Storage box (containers), then Overflow, then Dry shelf, then Dry box"
    assert "PETG: Rack 2, then Dry box, then Overflow, then Dry shelf" in page["panelAfterAdd"]     # an overflow place that names a material is an own place
    assert "pla+: Dry box, then Overflow, then Dry shelf" in page["panelAfterAdd"] and any(line.startswith("pla+: ") for line in page["panelAfterAdd"])
    assert page["editTitle"] == "Rack 2" and page["editButton"] == T("storage_save_location")
    assert page["typeFixed"] == [False, True] and page["typeFixedHint"] == [T("storage_error_type_fixed")]
    assert page["afterRename"] == ["Sealed stock", "Rack 1", "Rack two", "Storage box (containers)", "Overflow", "Dry shelf", "Dry box"]
    assert page["errInUse"] == "Storage box 11 and Storage box 12 hold spools. Move them first, or keep at least 12."
    assert page["boxFull"] == "9 of 13 containers used"
    assert page["anyToNone"] == {"fill": "none", "disabled": True, "hint": T("storage_fill_any_overflow_hint")}
    assert page["anyBack"] == {"disabled": False, "fill": "none", "hint": False}       # unticking does not put "Any material" back, but allows it again
    assert page["defaultLimitShown"] is True and page["noticeAfter"] is False
    assert page["errDefault"] == T("storage_error_remove_default_overflow") == "Make another location the default overflow first."


def test_closing_the_form_with_typed_values_asks_and_cancel_with_nothing_typed_does_not(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
let f = await openAdd();
$(".btn--ghost:not(.detail__close):not(.detail__back)", f).click();          // Cancel, nothing typed
await sleep(300);
out.plain = { open: !!form(), dialog: !!$("dialog[open]"), focus: document.activeElement === $("#set-storage .storage__bar .btn--primary") };
f = await openAdd();
setField(f, "name", "Typed");
$(".btn--ghost:not(.detail__close):not(.detail__back)", f).click();
const dlg = await until(() => $("dialog[open]"), "the leave question");
out.ask = { title: text($(".dialog__title", dlg)), buttons: [...dlg.querySelectorAll(".dialog__foot .btn")].map(text) };
$('[data-action="cancel"]', dlg).click();                                  // Stay
await until(() => !$("dialog[open]"), "the question to close");
out.stayed = { open: !!form(), value: form().elements.name.value };
$(".btn--ghost:not(.detail__close):not(.detail__back)", form()).click();
const dlg2 = await until(() => $("dialog[open]"), "the leave question");
$('[data-action="confirm"]', dlg2).click();                                // Leave without saving
await until(() => !form(), "the form to close");
out.left = { names: names(), dirty: dirty() };
""")
    assert page["plain"] == {"open": False, "dialog": False, "focus": True}
    assert page["ask"] == {"title": T("common_leave_title"), "buttons": [T("common_stay"), T("common_leave_without_saving")]}
    assert page["stayed"] == {"open": True, "value": "Typed"}
    assert page["left"] == {"names": START, "dirty": {"form": None, "link": False, "foot": False}}


def test_move_default_overflow_sealed_and_remove_change_the_unsaved_list_with_keyboard_reachable_buttons(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
// Move: the pressed button keeps its focus, the ends cannot move, the panel follows
const up = moveBtn("Rack 2", "up");
up.focus(); up.click(); await sleep(150);
await previewed();
out.moved = { names: names(), focus: document.activeElement === up, panel: panel()[0], dirty: dirty() };
up.click(); await sleep(150);
out.movedTwice = names();
up.click(); await sleep(150);                                              // now first: aria-disabled, does nothing
out.atTop = { names: names(), disabled: up.getAttribute("aria-disabled"), focus: document.activeElement === up };
const down = moveBtn("Dry shelf", "down");
down.click(); await sleep(100);
out.atEnd = { names: names(), disabled: down.getAttribute("aria-disabled") };
// the keyboard: Enter on a focused button presses it (a button), so there is no drag-only path
moveBtn("Rack 1", "down").focus();
out.focusable = document.activeElement.getAttribute("aria-label");
// the menus
out.menus = { rack: await menuLabels("Rack 1"), box: await menuLabels("Storage box (containers)"), sealed: await menuLabels("Sealed stock"), over: await menuLabels("Overflow"), shelf: await menuLabels("Dry shelf") };
await menuItem("Dry shelf", "Make default overflow");
out.afterDefault = { shelf: badges("Dry shelf"), overflow: badges("Overflow") };
await menuItem("Rack 1", "Sealed spools go here");
out.afterSealed = { rack: badges("Rack 1"), stock: badges("Sealed stock") };
await previewed();
out.panelAfter = panel();
// Remove: a dialog with the count; the focus goes to the row that took its place
$('[aria-haspopup="menu"]', rowOf("Rack 2")).click();
(await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === "Remove"), "Remove")).click();
let dlg = await until(() => $("dialog[open]"), "the remove question");
out.removeAsk = { title: text($(".dialog__title", dlg)), text: text($(".dialog__text", dlg)), buttons: [...dlg.querySelectorAll(".dialog__foot .btn")].map(text),
  danger: dlg.querySelector('[data-action="confirm"]').className };
$('[data-action="confirm"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close"); await sleep(150);
out.afterRemove = { names: names(), focus: document.activeElement.getAttribute("aria-label") };
// no spools: the other text
$('[aria-haspopup="menu"]', rowOf("Overflow")).click();
(await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === "Remove"), "Remove")).click();
dlg = await until(() => $("dialog[open]"), "the remove question");
out.noSpools = text($(".dialog__text", dlg));
$('[data-action="cancel"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close");
// refused: the default overflow and the sealed-spools location stay, the dialog says why
for (const name of ["Dry shelf", "Rack 1"]) {
  $('[aria-haspopup="menu"]', rowOf(name)).click();
  (await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === "Remove"), "Remove")).click();
  dlg = await until(() => $("dialog[open]"), "the remove question");
  $('[data-action="confirm"]', dlg).click();
  const said = await until(() => text($(".dialog__result .result__text", dlg)), "the refusal");
  (out.refused = out.refused || {})[name] = { said, open: dlg.open, still: names().includes(name) };
  $('[data-action="cancel"]', dlg).click();
  await until(() => !$("dialog[open]"), "the question to close");
}
// removing the last one that was Overflow (not default now) works and leaves the panel without it
$('[aria-haspopup="menu"]', rowOf("Overflow")).click();
(await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === "Remove"), "Remove")).click();
dlg = await until(() => $("dialog[open]"), "the remove question");
$('[data-action="confirm"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close"); await sleep(150);
await previewed();
out.final = { names: names(), panel: panel(), dirty: dirty() };
""")
    assert page["moved"]["names"] == ["Sealed stock", "Rack 2", "Rack 1", "Storage box (containers)", "Overflow", "Dry shelf"] and page["moved"]["focus"] is True
    assert page["moved"]["panel"] == "PETG: Rack 2, then Overflow, then Dry shelf"
    assert page["moved"]["dirty"] == {"form": "dirty", "link": True, "foot": True}
    assert page["movedTwice"][0] == "Rack 2"
    assert page["atTop"] == {"names": ["Rack 2", "Sealed stock", "Rack 1", "Storage box (containers)", "Overflow", "Dry shelf"], "disabled": "true", "focus": True}
    assert page["atEnd"] == {"names": ["Rack 2", "Sealed stock", "Rack 1", "Storage box (containers)", "Overflow", "Dry shelf"], "disabled": "true"}
    assert page["focusable"] == T("storage_move_down", name="Rack 1")
    make_default, make_sealed, remove = T("storage_make_default_overflow"), T("storage_sealed_here"), T("common_remove")
    print_label = T("adv_storage_label")
    assert page["menus"] == {
        "rack": [make_sealed, print_label, remove], "box": [print_label, remove],
        "sealed": [print_label, remove], "over": [make_sealed, print_label, remove],
        "shelf": [make_default, make_sealed, print_label, remove],
    }
    assert page["afterDefault"] == {"shelf": [T("storage_badge_overflow"), T("storage_badge_default_overflow")], "overflow": [T("storage_badge_overflow")]}
    assert page["afterSealed"] == {"rack": [T("storage_badge_sealed")], "stock": []}
    assert page["removeAsk"]["title"] == T("storage_remove_title", name="Rack 2") == "Remove Rack 2?"
    assert page["removeAsk"]["text"] == ("7 spools are recorded there. They keep that location until you move them; it is no longer offered for new spools.")
    assert page["removeAsk"]["buttons"][-2:] == [T("common_cancel"), T("common_remove")] and "btn--danger" in page["removeAsk"]["danger"]
    assert page["afterRemove"]["names"] == ["Sealed stock", "Rack 1", "Storage box (containers)", "Overflow", "Dry shelf"]
    assert page["afterRemove"]["focus"] == T("settings_storage_edit_name", name="Rack 1") or page["afterRemove"]["focus"].startswith("Edit ")
    assert page["noSpools"] == "2 spools are recorded there. They keep that location until you move them; it is no longer offered for new spools."
    assert page["refused"] == {"Dry shelf": {"said": "Make another location the default overflow first.", "open": True, "still": True},
                               "Rack 1": {"said": "Choose another location for sealed spools first.", "open": True, "still": True}}
    assert page["final"]["names"] == ["Sealed stock", "Rack 1", "Storage box (containers)", "Dry shelf"]
    assert not any(line.startswith("PETG") for line in page["final"]["panel"]) and page["final"]["dirty"]["form"] == "dirty"


def test_undo_restores_the_list_and_save_sends_the_whole_list_once_and_says_what_was_renamed(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
// Undo changes brings the list back as it was read
moveBtn("Rack 1", "up").click(); await sleep(100);
await menuItem("Rack 2", "Sealed spools go here");
out.beforeUndo = { names: names(), dirty: dirty() };
$('#set-storage [data-action="undo-changes"]').click(); await sleep(300);
out.afterUndo = { names: names(), dirty: dirty(), badges: badges("Sealed stock"), panel: panel().length };
// rename a location that holds spools, move another, add one; one Save
let f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the editor to close");
moveBtn("Dry shelf", "up").click(); await sleep(100);
f = await openAdd(); setField(f, "name", "Spare"); await submit(f);
await until(() => !form(), "the editor to close");
out.beforeSave = { names: names(), dirty: dirty() };
$("#set-storage [type=submit]").click();
await until(() => $("#set-storage") && $("#set-storage .group__foot .result__text") && text($("#set-storage .group__foot .result__text")).startsWith("Storage locations saved"), "the saved result");
await sleep(500);
out.saved = text($("#set-storage .group__foot .result__text"));
out.after = { names: names(), dirty: dirty(), summary: text($('.settings__row[data-id="storage"] .settings__state')), rack: cells("PLA rack 1").full, spare: cells("Spare").full };
// nothing changed: the form group says so
$("#set-storage [type=submit]").click(); await sleep(300);
out.nothing = await until(() => { const r = text($("#set-storage .group__foot .result__text")); return r && r !== out.saved ? r : null; }, "Nothing changed");
""")
    assert page["beforeUndo"]["names"] == ["Sealed stock", "Rack 1", "Rack 2", "Storage box (containers)", "Overflow", "Dry shelf"][:0] + ["Rack 1", "Sealed stock", "Rack 2", "Storage box (containers)", "Overflow", "Dry shelf"]
    assert page["beforeUndo"]["dirty"]["form"] == "dirty"
    assert page["afterUndo"] == {"names": START, "dirty": {"form": None, "link": False, "foot": False}, "badges": [T("storage_badge_sealed")], "panel": 4}
    assert page["beforeSave"]["names"] == ["Sealed stock", "PLA rack 1", "Rack 2", "Storage box (containers)", "Dry shelf", "Overflow", "Spare"]
    assert page["saved"] == "Storage locations saved. Renamed Rack 1 to PLA rack 1. 18 spools updated."
    assert page["after"]["dirty"] == {"form": None, "link": False, "foot": False}
    assert page["after"]["names"] == ["Sealed stock", "PLA rack 1", "Rack 2", "Storage box (containers)", "Dry shelf", "Overflow", "Spare"]
    assert page["after"]["summary"] == T("settings_state_storage", count=7) and page["after"]["rack"] == "18 of 20 spools" and page["after"]["spare"] == "0 spools"
    assert page["nothing"] == T("common_nothing_changed")


def test_the_converted_notice_shows_for_a_set_named_with_containers_in_brackets_and_goes_when_it_is_renamed(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
out.before = text($("#set-storage .banner--info"));
const f = await openEdit("Storage box (containers)");
setField(f, "name", "Boxes");
await submit(f);
await until(() => !form(), "the editor to close");
$("#set-storage [type=submit]").click();
await until(() => text($("#set-storage .group__foot .result__text")) && text($("#set-storage .group__foot .result__text")).startsWith("Storage locations saved"), "the saved result");
await sleep(500);
out.after = !!$("#set-storage .banner--info");
out.names = names();
""")
    assert page["before"] == T("storage_notice_converted") == "Storage locations were converted. Check them."
    assert page["after"] is False and page["names"][3] == "Boxes"


def test_a_name_that_is_a_container_name_is_refused_both_ways_with_the_names_taken_from_the_data(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
// a bulk name equal to a container of the prefixed set ("Storage box 05"), checked at the Name field from the set's data
let f = await openAdd();
setField(f, "name", "storage box 05");
await submit(f);
out.clash = err(f, "name");
// the other way: "Storage box 13" is fine until the set grows to 13; the Hub then refuses, and the text is shown at the Name field
setField(f, "name", "Storage box 13");
await submit(f);
await until(() => !form(), "the editor to close");
out.added = names();
f = await openEdit("Storage box (containers)");
setField(f, "count", "13");
await submit(f);
await until(() => !form(), "the editor to close");
$("#set-storage [type=submit]").click();
await until(() => form() && err(form(), "name"), "the refusal at the Name field");
await until(() => text($("#set-storage .group__foot .result__text")), "the refusal line");
out.refusal = err(form(), "name");
out.title = text($(".detail__title", form()));
out.result = text($("#set-storage .group__foot .result__text"));
out.state = $("#set-storage").dataset.state;
""")
    set_name = "Storage box (containers)"
    assert page["clash"] == T("storage_error_container_name", name="storage box 05", set=set_name)
    assert page["added"][-1] == "Storage box 13"
    want = "Storage box 13 is the name of a container in Storage box (containers). Choose another name."
    assert page["refusal"] == want and page["title"] in (set_name, "Storage box 13") and page["state"] == "dirty"
    assert page["result"] and want in page["result"]


def test_a_refusal_of_the_hub_is_said_at_its_row_and_in_the_result_and_the_list_stays_unsaved(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
// two rows with one name can only come from outside the form (the form checks it): the Hub's answer is what is shown
const input = $("#set-storage").elements.locations;
const list = JSON.parse(input.value);
list[2].name = list[1].name;
input.value = JSON.stringify(list);
input.dispatchEvent(new Event("change", { bubbles: true }));
await sleep(100);
$("#set-storage [type=submit]").click();
await until(() => text($("#set-storage .group__foot .result__text")), "the refusal");
await sleep(200);
out.result = text($("#set-storage .group__foot .result__text"));
out.rowErrors = rowEls().map((r) => text($(".storage__errors", r)));
out.state = $("#set-storage").dataset.state;
""")
    assert page["result"] == T("storage_error_name_taken", name="Rack 1") + " Nothing was saved."
    assert page["rowErrors"][2] and "There is already a location called" in page["rowErrors"][2] and not any(page["rowErrors"][i] for i in (0, 1, 3, 4, 5))
    assert page["state"] == "dirty"


# ----- readable in all four looks at every width -----
# every text a row draws (name, type, marks, how full, what it takes), measured as drawn and with long texts put in; and the
# form of Add, opened in each look: no sideways scrolling, fields not squeezed
MEASURE = r"""
const LONG = ["Garage shelf, left side, top row", "Individual containers and more", "PLA, PETG, ABS, ASA, TPU, PA-CF", "18 of 20 spools in this place"];
const readable = [];
const pageW = () => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth });
const TEXTS = '.storage__name, .storage__type, .storage__badges .status, .storage__text, .storage__places li';
const measure = (look, label) => {
  for (const el of document.querySelectorAll(TEXTS)) {
    if (!el.getClientRects().length || !el.textContent.trim()) continue;
    const cs = getComputedStyle(el), lh = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.4, box = el.getBoundingClientRect(), item = el.closest(".coll__item, .storage__panel");
    readable.push({ look, label, text: el.textContent.trim().slice(0, 40), w: Math.round(box.width), em: Math.round(box.width / parseFloat(cs.fontSize) * 10) / 10,
      lines: Math.round(box.height / lh), inside: !item || box.right <= item.getBoundingClientRect().right + 1 });
  }
  for (const b of document.querySelectorAll("#set-storage .coll--storage .actions .btn")) {
    const box = b.getBoundingClientRect(), item = b.closest(".coll__item").getBoundingClientRect();
    readable.push({ look, label, text: "button " + (b.getAttribute("aria-label") || ""), w: Math.round(box.width), em: 99, lines: 1, inside: box.right <= item.right + 1 && box.left >= item.left - 1 && box.width >= 32 });
  }
};
const forms = [];
for (const look of ["console", "workbench", "palette", "panes"]) {
  document.documentElement.setAttribute("data-look", look);
  location.hash = "#settings/storage";
  await sleep(600);
  measure(look, "real");
  const here = pageW();
  const saved = [...document.querySelectorAll("#set-storage .storage__name, #set-storage .storage__type, #set-storage .storage__text")].map((e) => [e, e.textContent]);
  let i = 0;
  for (const [e] of saved) e.textContent = LONG[i++ % LONG.length];
  await sleep(200);
  measure(look, "long");
  const long = pageW();
  for (const [e, t1] of saved) e.textContent = t1;
  // the form of a row with spools and the Add form
  const ed = (name) => $(".btn:not(.btn--icon)", rowOf(name));
  for (const what of ["edit", "add"]) {
    (what === "edit" ? ed("Rack 1") : $("#set-storage .storage__bar .btn--primary")).click();
    await until(() => form(), "the form");
    await sleep(500);
    const f = form(), name = f.elements.name.getBoundingClientRect(), box = f.getBoundingClientRect();
    forms.push({ look, what, nameW: Math.round(name.width), formW: Math.round(box.width), inView: box.left >= -1 && box.right <= innerWidth + 1, page: pageW(),
      foot: f.querySelector("[type=submit]").getBoundingClientRect().right <= innerWidth + 1 });
    $(".btn--ghost:not(.detail__close):not(.detail__back)", f).click();
    await until(() => !form() && !$("dialog[open]"), "the form to close");
    await sleep(200);
  }
  forms.push({ look, what: "pages", here, long });
}
out.readable = readable; out.forms = forms; out.vw = document.documentElement.clientWidth;
"""


@pytest.mark.parametrize("width", [1280, 1776, 1024, 768, 390])
def test_the_list_and_its_form_are_readable_in_all_four_looks(hub, tmp_path, width):
    page = _drive_storage(hub, tmp_path, MEASURE, width=width)
    seen = page["readable"]
    assert {c["look"] for c in seen} == {"console", "workbench", "palette", "panes"} and any(c["label"] == "long" for c in seen)
    assert len([c for c in seen if c["label"] == "real" and c["text"].startswith("button")]) >= 4 * 6 * 4
    bad = [(c["look"], c["label"], c["text"], c["w"], c["em"], c["lines"]) for c in seen if c["lines"] > 2 or (c["em"] < 8 and c["lines"] > 1)]
    assert not bad, (width, "a text squeezed to a sliver or wrapped past two lines", bad)
    outside = [(c["look"], c["label"], c["text"]) for c in seen if not c["inside"]]
    assert not outside, (width, "something drawn outside its row", outside)
    for entry in page["forms"]:
        if entry["what"] == "pages":
            for state in ("here", "long"):
                assert entry[state]["sw"] <= entry[state]["cw"], (width, entry["look"], state, "the page scrolls sideways", entry[state])
            continue
        assert entry["inView"] and entry["foot"] and entry["page"]["sw"] <= entry["page"]["cw"], (width, entry)
        assert entry["nameW"] >= 140, (width, entry, "the Name field is squeezed")


OPEN_WIDTH = r"""
const widths = [];
for (const look of ["console", "workbench", "palette", "panes"]) {
  document.documentElement.setAttribute("data-look", look);
  await sleep(300);
  for (const what of ["add", "edit"]) {
    if (what === "add") await openAdd(); else await openEdit("Rack 1");
    await sleep(400);
    const group = $("#set-storage").getBoundingClientRect(), coll = $("#set-storage .coll--storage").getBoundingClientRect();
    const edit = $(".btn:not(.btn--icon)", rowOf("Rack 2")).getBoundingClientRect();
    const list = $(".settings__list"), back = $(".settings__back");
    widths.push({ look, what, group: Math.round(group.width), coll: Math.round(coll.width), editH: Math.round(edit.height), visible: group.width > 0,
                  list: Math.round(list.getBoundingClientRect().width), back: getComputedStyle(back).display !== "none" });
    $(".btn--ghost:not(.detail__close):not(.detail__back)", form()).click();
    await until(() => !form() && !$("dialog[open]"), "the form to close");
    await sleep(200);
  }
}
out.widths = widths;
"""


@pytest.mark.parametrize("width", [1280, 1776])
def test_the_list_keeps_a_readable_width_with_the_add_or_edit_form_open(hub, tmp_path, width):
    """In Panes the open editor sat beside Settings' own list and left the group 185 px (rows stacked as cards,
    buttons wrapped). With the form open every look keeps the group and its list wide, and the Edit button on one line."""
    seen = _drive_storage(hub, tmp_path, OPEN_WIDTH, width=width)["widths"]
    assert {(w["look"], w["what"]) for w in seen} == {(l, k) for l in ("console", "workbench", "palette", "panes") for k in ("add", "edit")}
    for w in seen:
        floor = (480, 300) if w["look"] == "panes" else (700, 600)
        assert w["group"] >= floor[0] and w["coll"] >= floor[1], (width, w, "the group is squeezed beside the open form")
        assert w["editH"] <= 48, (width, w, "the Edit button wrapped")
        if w["look"] == "panes":  # the list of groups stays while the group keeps its width, and gives way to Back only when it would not
            assert (w["list"] > 0) == (width >= 1776) and w["back"] == (width < 1776), (width, w, "the Settings list shows or hides wrongly")


# page script: imports a list that adds Annex and notes the id it was given
IMPORT_ANNEX = r"""
$(".storage__barmore").click();
await until(() => $('[data-action="import-csv"]'), "storage csv menu");
$('[data-action="import-csv"]').click();
await until(() => $("#csv-import-locations input[type=file]"), "storage import drawer");
const locIn = $("#csv-import-locations input[type=file]");
const locDt = new DataTransfer();
locDt.items.add(new File(["name,type,limit\nAnnex,bulk,12\n"], "locs.csv", { type: "text/csv" }));
locIn.files = locDt.files;
locIn.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => $("#csv-import-locations tbody tr") && !$("#csv-import-locations .btn--primary").disabled, "storage preview row");
out.locPreview = text($("#csv-import-locations tbody"));
$("#csv-import-locations .btn--primary").click();
await until(() => names().includes("Annex") && !$("#csv-import-locations"), "storage imported");
"""


# page script: helpers that save the list and record the id of Annex in what is sent and stored
CHECK_STORAGE_SAVE = r"""
const read = globalThis.api;
const path = "settings/storage";
const annex = list => list.find(r => r.name === "Annex")?.id ?? null;
const editLimit = async () => {
  const f = await openEdit("Rack 1");
  setField(f, "limit", "25");
  await submit(f);
  await until(() => !form(), "limit applied");
};
const save = () => $("#set-storage [type=submit]").click();
const undoMove = async () => {
  moveBtn("Rack 1", "down").click();
  await until(() => names()[2] === "Rack 1", "move");
  $('#set-storage [data-action="undo-changes"]').click();
  await until(() => names()[1] === "Rack 1", "undo");
  out.undo = names();
};
const checkSave = async () => {
  globalThis.api = async (url, body) => {
    if (url !== path || !body) return read(url, body);
    out.sent = annex(body.locations);
    out.base = annex(body.base_locations);
    try { return await read(url, body); } finally { out.finished = true; }
  };
  save();
  await until(() => out.finished, "second write");
  const fresh = (await read(path)).locations;
  out.fresh = annex(fresh);
  out.limit = fresh.find(r => r.name === "Rack 1").limit;
};
await unlock();
"""


def _check_annex(page):
    assert page["assigned"]
    assert page["undo"] == START + ["Annex"], page
    assert page["base"] == page["sent"] == page["fresh"] == page["assigned"], page
    assert page["limit"] == 25


def test_storage_import_undo_keeps_assigned_id(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + IMPORT_ANNEX + r"""
out.assigned = annex((await read(path)).locations);
await undoMove();
await editLimit();
await checkSave();
""")
    _check_annex(page)


def test_storage_add_undo_keeps_assigned_id_during_quiet_reload(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
const f = await openAdd();
setField(f, "name", "Annex");
await submit(f);
await until(() => !form(), "new location");
let release;
globalThis.api = async (url, body) => {
  const response = await read(url, body);
  if (url === path && body) out.assigned = annex(response.locations);
  if (url === path && !body && out.assigned) await new Promise(resolve => { release = resolve; });
  return response;
};
save();
await until(() => release, "quiet reload");
await undoMove();
await editLimit();
release();
await settled();
out.dirty = dirty().form;
await checkSave();
""")
    _check_annex(page)
    assert page["dirty"] == "dirty"


def test_storage_stale_baseline_shows_reload_and_keeps_edit(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
await editLimit();
const before = JSON.parse($("#set-storage").elements.locations.value);
before.find(r => r.name === "Rack 1").limit = 20;
const changed = structuredClone(before);
changed.find(r => r.name === "Dry shelf").limit = 13;
await read(path, { locations: changed, base_locations: before, code: "__CODE__" });
globalThis.api = async (url, body) => {
  try { return await read(url, body); }
  catch (e) { if (url === path) out.status = e.status; throw e; }
};
save();
await until(() => out.status && text($("#set-storage .group__foot .result__text")), "conflict");
out.buttons = [...document.querySelectorAll("#set-storage button")].filter(shown).map(text);
out.dirty = dirty().form;
out.limit = cells("Rack 1").full;
out.fresh = (await read(path)).locations.find(r => r.name === "Dry shelf").limit;
""")
    assert page["status"] == 409 and T("restart_reload") in page["buttons"]
    assert page["dirty"] == "dirty" and page["limit"] == "18 of 25 spools"
    assert page["fresh"] == 13



@pytest.mark.parametrize("width", [1280, 390])
def test_container_clash_row_warn_and_import_csv_on_storage_and_spools(hub, tmp_path, width, monkeypatch):
    st = storage.current()
    st.locations.insert(1, Location("Rack", type=storage.CONTAINERS, count=2, prefix="Rack "))
    st.locations.insert(2, Location("Rack 01", type=storage.BULK))
    with monkeypatch.context() as m:
        m.setattr(storage, "check", lambda *a, **k: None)
        storage.save(st)
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(300);
const clashRow = rowEls().find((r) => text($(".storage__name", r)) === "Rack 01");
out.clash = text($(".storage__clash", clashRow));
""" + IMPORT_ANNEX + r"""
out.locAfter = names();
""", width=width)
    assert page["clash"] == "Same name as a container in Rack."
    assert "Annex" in page["locPreview"] and "Annex" in page["locAfter"]


@pytest.mark.parametrize("width", [1280, 390])
def test_spoolman_down_shows_visible_notice_and_unknown_remove_count(hub, tmp_path, width, monkeypatch):
    from spoolwarden import inventory
    from spoolwarden.spoolman import SpoolmanError
    monkeypatch.setattr(inventory, "_used_locations", lambda sm: (_ for _ in ()).throw(SpoolmanError("down", 0)))
    page = _drive_storage(hub, tmp_path, r"""
out.notice = text($('[data-notice="spoolman_unreachable"]'));
$('[aria-haspopup="menu"]', rowOf("Rack 1")).click();
const item = await until(() => [...document.querySelectorAll(".menu__item")].find((b) => text(b) === "Remove"), "Remove menu item");
item.click();
const dlg = await until(() => $("dialog[open]"), "remove dialog");
out.removeBody = text($("dialog[open] p:not(.result)"));
$("dialog[open] .btn:not(.btn--danger)").click();
""", width=width)
    assert page["notice"] == T("common_spoolman_unreachable")
    assert page["removeBody"] == T("storage_remove_body_unknown")
    assert "No spools are recorded there." not in page["removeBody"]


def test_csv_import_rejects_oversized_file_before_reading(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(300);
$(".storage__barmore").click();
await until(() => $('[data-action="import-csv"]'), "storage csv menu");
$('[data-action="import-csv"]').click();
await until(() => $("#csv-import-locations input[type=file]"), "storage import drawer");
const locIn = $("#csv-import-locations input[type=file]");
const big = new File([new Uint8Array(5 * 1024 * 1024 + 10)], "big.csv", { type: "text/csv" });
const dt = new DataTransfer();
dt.items.add(big);
locIn.files = dt.files;
locIn.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => text($("#csv-import-locations .field__error")), "size error");
out.err = text($("#csv-import-locations .field__error"));
out.checkDisabled = $("#csv-import-locations .actions .btn:not(.btn--ghost):not(.btn--primary)").disabled;
""")
    assert page["err"] == T("hub_csv_too_large")
    assert page["checkDisabled"] is True


# Delay the actual preview response after the mounted route has answered. Keep save and job traffic real.
PREVIEW_BARRIER = CHECK_STORAGE_SAVE + r"""
let release;
out.posts = 0; out.answers = [];
const errors = () => rowEls().filter(r => text($(".storage__errors",r))).map(r => [r.dataset.id,text($(".storage__errors",r))]);
const draft = () => JSON.parse($("#set-storage").elements.locations.value).find(x=>x.id==="loc-2");
globalThis.api = async (url, body, ...args) => {
  if (url === path && body) out.posts++;
  const r = await read(url,body,...args);
  if (url === path+"/preview") {
    out.answers.push({ok:r.ok,errors:r.errors});
    if (out.answers.length === 1) {
      await new Promise(resolve => {release=resolve;});
      out.released=true;
    }
  }
  return r;
};
const change = async (name,n) => {
  const f = await openEdit(name);
  setField(f,"name","Case"); setField(f,"count",String(n)); await submit(f);
  await until(()=>!form(),"editor closed");
};
await change("Box",3);
await until(()=>release,"first preview arrived");
const resume = async () => {release(); await until(()=>out.released,"response delivered"); await settled();};
"""


@pytest.fixture
def preview_inventory(stock, monkeypatch):
    from test_storage_plan_compat import Inventory

    storage.save(Storage([Location("Peer",limit=9),Location("Box",CONTAINERS,count=3,fill=ANY),
                          Location("Sealed",sealed=True),Location("Overflow",overflow=True,default_overflow=True)]))
    sm = Inventory(["Box 01"]*21 + ["Case 04"])
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.Spoolman",lambda *a,**kw:sm)
    return sm


@pytest.mark.parametrize("width", [1280,390])
def test_preview_capacity_on_row_and_count_before_one_corrected_save(hub, tmp_path, preview_inventory, width):
    sm = preview_inventory
    page = _drive_storage(hub,tmp_path,PREVIEW_BARRIER + r"""
const anchor = $(".btn:not(.btn--icon)",rowOf("Case"));
anchor.focus();
await resume();
out.focus = document.activeElement === anchor;
out.before = [errors(),dirty().form,draft().count,out.posts];
const advice = $(".storage__errors",rowOf("Case"));
out.visible = shown(advice) && advice.innerText.includes("Case 04");
out.live = !!advice.querySelector('[role=status],[aria-live=polite]') || advice.getAttribute("role")==="status";
const f = await openEdit("Case"), c = f.elements.count;
out.field = err(f,"count");
out.associated = c.getAttribute("aria-invalid")==="true" &&
  c.getAttribute("aria-describedby").split(" ").some(id=>text(document.getElementById(id))?.includes("Case 04"));
setField(f,"count","4");
out.clear = err(f,"count")===null && c.getAttribute("aria-invalid")!=="true";
await submit(f);
await until(()=>!form() && out.answers.length===2,"corrected preview");
await settled();
out.corrected = [errors(),dirty().form,draft().count,out.posts];
save();
await until(()=>$("#set-storage > .group__foot .result[data-state=ok]"), "save receipt");
await settled();
out.saved = text($("#set-storage > .group__foot .result"));
out.fresh = (await read(path)).locations[1];
""",width=width)
    print("capacity",width,page)
    storage._cache = None
    row = storage.load().by_name("Case")
    assert (row.id,row.count,row.container_prefix()) == ("loc-2",4,"Case ")
    assert len(sm.moves)==len(set(sm.moves))==21 and sm.spools[-1]["location"]=="Case 04"
    assert page["posts"]==1 and page["fresh"]["count"]==4 and page["fresh"]["id"]=="loc-2"
    assert page["visible"] and page["focus"] and page["live"] and page["associated"]
    error, = page["answers"][0]["errors"]
    assert error["id"]=="loc-2" and error["field"]=="count" and page["answers"][1]["ok"]
    assert page["before"][1:]==["dirty",3,0] and page["corrected"]==[[],"dirty",4,0]
    (ident,message), = page["before"][0]
    assert ident=="loc-2" and page["clear"]
    for value in (message,page["field"]):
        assert T("storage_field_count") in value and error["error"] in value and error["fix"] in value


@pytest.mark.parametrize("action",["draft","edit","move","undo","save","lock","jump","hash"])
def test_old_capacity_preview_cannot_replace_newer_feedback(hub,tmp_path,preview_inventory,action):
    original = storage._file().read_bytes()
    page = _drive_storage(hub,tmp_path,PREVIEW_BARRIER + 'const action="'+action+'";\n' + r"""
if(action==="edit"){
  await change("Case",4);
  await until(()=>out.answers.length===2,"newer response");
} else if(action==="draft"){
  const f=await openEdit("Case");
  setField(f,"count","4"); f.elements.count.focus();
} else if(action==="move"){
  moveBtn("Case","up").click();
  await until(()=>out.answers.length===2,"reordered response");
  await settled();
  out.first = names()[0];
} else if(action==="undo"){
  $('#set-storage [data-action="undo-changes"]').click();
  await until(()=>names().includes("Box"),"undo");
} else if(action==="save"){
  const input = $("#set-storage").elements.locations;
  const invalid=JSON.parse(input.value);
  invalid[1].name=invalid[0].name;
  input.value=JSON.stringify(invalid);
  input.dispatchEvent(new Event("change",{bubbles:true}));
  save();
  await until(()=>form() && err(form(),"name"),"save refusal");
  out.server=err(form(),"name");
} else if(action==="lock"){
  SW.setLock("locked"); await unlock();
} else if(action==="jump"){
  $('.subnav__link[data-id="general"]').click();
  out.jump=location.hash==="#settings/general";
} else {
  location.hash="#settings/general";
  await until(()=>location.hash==="#settings/general","new group");
  await settled();
}
out.before=errors();
await resume();
out.after=errors();
out.current=draft();
out.dirty=dirty().form;
if(action==="draft") out.focus=form().elements.count===document.activeElement && !err(form(),"count");
if(action==="save") out.serverAfter=err(form(),"name");
""")
    print("boundary",action,page)
    assert storage._file().read_bytes()==original and not preview_inventory.moves
    assert page["posts"]==int(action=="save") and page["answers"][0]["errors"][0]["id"]=="loc-2"
    assert page["before"]==page["after"]
    if action=="move":
        assert page["first"]=="Case" and page["after"][0][0]=="loc-2" and len(page["after"])==1
    elif action=="save":
        assert page["server"]==page["serverAfter"] and page["server"] in page["after"][0][1]
    else:
        assert not page["after"]
    if action=="edit":
        assert page["current"]["count"]==4 and page["dirty"]=="dirty"
    if action=="draft":
        assert page["focus"]
    if action=="jump":
        assert page["jump"]


# A rename of more than 20 spools is a real job of the Hub. The page's read of the list after that job is held once.
RENAME_JOB = CHECK_STORAGE_SAVE + r"""
let release, done = false, held = false;
globalThis.api = async (url, body, ...args) => {
  const r = await read(url, body, ...args);
  if (url === path && body) out.job = r.saved === false;
  if (url === path + "/job") done = r.state === "done";
  if (url === path && !body && done && !held) {
    held = true;
    await new Promise(resolve => { release = resolve; });
  }
  return r;
};
const footer = () => $("#set-storage > .group__foot .result");
const reload = () => [...document.querySelectorAll("#set-storage .btn")].find(b => text(b) === "__RELOAD__");
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
"""


@pytest.fixture
def many_spools(stock, monkeypatch):
    """45 spools at Rack 1, so that renaming it is a job; no job of another test is left over."""
    from spoolwarden import storage_api
    from test_storage_api import FakeSm, spools

    sm = FakeSm(spools(*["Rack 1"] * 45))
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.configured_client", lambda *a, **k: sm)
    monkeypatch.setattr(storage_api, "_job", None)
    return sm


def _rename_script(body):
    return (RENAME_JOB + body).replace("__RELOAD__", T("restart_reload"))


def test_a_finished_rename_job_is_saved_when_the_section_was_left(hub, tmp_path, many_spools):
    page = _drive_storage(hub, tmp_path, _rename_script(r"""
const old = $("#set-storage");
save();
await until(() => release, "the read after the job");
location.hash = "#settings/general";
await settled();
release();
await until(() => $("#set-storage") !== old || footer().dataset.state === "bad", "the end of the save");
await settled();
out.state = footer().dataset.state || null;
out.said = text(footer());
location.hash = "#settings/storage";
await settled();
out.names = names(); out.dirty = dirty().form;
const g = await openEdit("Dry shelf");
setField(g, "limit", "14");
await submit(g);
await until(() => !form(), "the second edit");
globalThis.api = async (url, body, ...args) => {
  if (url !== path || !body) return read(url, body, ...args);
  try { const r = await read(url, body, ...args); out.second = r.saved; return r; } catch (e) { out.second = e.status; throw e; }
};
save();
await until(() => out.second !== undefined, "the second save");
"""))
    assert page["job"] is True and all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    assert page["state"] != "bad" and "Superseded" not in (page["said"] or ""), page
    assert page["names"][1] == "PLA rack 1" and page["dirty"] is None
    assert page["second"] is True, "the second save was refused as a conflict with the page's own first save"
    storage._cache = None
    assert storage.load().by_name("Dry shelf").limit == 14


def test_a_finished_rename_job_is_no_failure_while_an_editor_is_open(hub, tmp_path, many_spools):
    page = _drive_storage(hub, tmp_path, _rename_script(r"""
save();
await until(() => release, "the read after the job");
const g = await openEdit("Dry shelf");
setField(g, "limit", "14");
release();
await until(() => shown(reload()) || footer().dataset.state === "bad", "the end of the save");
await settled();
out.state = footer().dataset.state || null;
out.said = text(footer());
out.reload = shown(reload());
out.draft = form() && form().elements.limit.value;
"""))
    assert page["job"] is True and all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    assert page["state"] != "bad" and "Superseded" not in (page["said"] or ""), page
    assert page["reload"] and page["draft"] == "14", "the open editor is lost, or nothing offers the saved list"
    # what Reload the page does: the page is read again, and the next save has the list of the first one as its base
    again = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
out.names = names();
const f = await openEdit("Dry shelf");
setField(f, "limit", "14");
await submit(f);
await until(() => !form(), "the second edit");
save();
await until(() => $('#set-storage > .group__foot .result[data-state]'), "the second save");
out.state = $("#set-storage > .group__foot .result").dataset.state;
""")
    assert again["names"][1] == "PLA rack 1" and again["state"] == "ok"
    storage._cache = None
    assert storage.load().by_name("Dry shelf").limit == 14


@pytest.mark.parametrize("kind", ["refused", "failed"])
def test_a_rename_job_that_did_not_finish_says_why(hub, tmp_path, many_spools, kind):
    from spoolwarden import datastore_mode
    from spoolwarden.inventory_client import InventoryError

    refusal = datastore_mode.DatastoreRefused("sealed_source", "/private/store")

    def stop(path, body):
        raise refusal if kind == "refused" else InventoryError("down", 500)

    many_spools.patch = stop
    page = _drive_storage(hub, tmp_path, _rename_script(r"""
save();
await until(() => footer().dataset.state === "bad", "the failed job");
await settled();
out.state = footer().dataset.state;
out.said = text(footer());
out.dirty = dirty().form;
out.reload = shown(reload());
"""))
    assert page["job"] is True and page["state"] == "bad" and page["dirty"] == "dirty"
    assert page["reload"], "the Hub may refuse the next save of this page, and nothing offers the saved list"
    assert "/private/store" not in page["said"]
    if kind == "refused":
        assert refusal.reason in page["said"] and refusal.action in page["said"]
    else:
        assert "The inventory service may be down." in page["said"]
    storage._cache = None
    assert storage.load().by_name("Rack 1"), "the list changed although the job did not finish"


# The read of the list after a finished write, on the network side of the page's own transport. It is held until release(),
# then it ends as END says; a timeout is the transport's own, which is shortened here for this one read.
END_OF_READ = r"""
let release, armed = false, reads = 0, posts = 0;
const realFetch = globalThis.fetch, realTimer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...a) => realTimer(fn, ms === 30000 && armed && "__END__" === "timeout" ? 2500 : ms, ...a);
globalThis.fetch = async (url, init = {}) => {
  const at = new URL(url, location.href).pathname, write = init.method === "POST";
  if (at === "/setup/api/settings/storage" && !write && armed) {
    armed = false; ++reads;
    if ("__END__" === "timeout") await new Promise((_, no) => {
      release = () => {};
      init.signal.addEventListener("abort", () => no(new DOMException("aborted", "AbortError")));
    });
    await new Promise(resolve => { release = resolve; });
    if ("__END__" === "network") throw new TypeError("Failed to fetch");
    if ("__END__" === "error") return new Response(JSON.stringify({ error: "the list is away" }), { status: 500, headers: { "Content-Type": "application/json" } });
  }
  if (at === "/setup/api/settings/storage" && write) ++posts;
  const r = await realFetch(url, init);
  if (at === "/setup/api/settings/storage/job" && (await r.clone().json()).state === "done") armed = true;
  if (at === "/setup/api/import/locations" && String(url).includes("dry_run=0")) armed = true;
  return r;
};
"""

# What the page shows after a save, and a second save. The script before it counts the saves sent in `posts`.
SAID = r"""
const footer = () => $("#set-storage > .group__foot .result");
const reload = () => [...document.querySelectorAll("#set-storage .btn")].find(b => text(b) === "__RELOAD__");
const told = () => [...document.querySelectorAll("#set-storage .banner--warn")].filter(b => shown(b) && !b.dataset.notice).map(text);
const look = () => ({ state: footer().dataset.state || null, said: text(footer()), told: told(), reload: shown(reload()), dirty: dirty().form, names: names() });
const again = async () => {                 // a second save without a reload
  const before = posts;
  SW.result(footer(), null);
  save();
  await until(() => posts > before || footer().dataset.state === "bad", "the second save");
  await until(() => footer().dataset.state !== "run" && footer().dataset.state && text(footer()), "its end");
  out.second = { ...look(), sent: posts - before, limit: JSON.parse($("#set-storage").elements.locations.value).find(r => r.name === "Dry shelf").limit };
};
"""

REASON = {"network": "storage_read_no_answer", "timeout": "common_timeout"}     # what the page says about each failed read


def _end_script(end, body):
    return CHECK_STORAGE_SAVE + (END_OF_READ + SAID + body).replace("__END__", end).replace("__RELOAD__", T("restart_reload"))


def _behind(end, saved=None):
    """The notice about the older list. `saved`: the text that says what is saved, where the footer does not say it."""
    if end == "late":
        told = T("storage_list_old")
    else:
        told = T("storage_list_unread").replace("{reason}", T(REASON[end]) if end in REASON else "The list is away.")
    return f"{T(saved)} {told}" if saved else told


def _check_refused_second_save(page):
    """The draft stays, the Hub gets no list with the old base, and the page says what to do."""
    second = page["second"]
    assert second["state"] == "bad" and T("storage_old_list_refused") in second["said"], second
    assert second["sent"] == 0 and second["dirty"] == "dirty" and second["limit"] == 14 and second["reload"], second
    storage._cache = None
    assert storage.load().by_name("Dry shelf").limit == 10


@pytest.mark.parametrize("editor", [False, True], ids=["no editor", "open editor"])
@pytest.mark.parametrize("end", ["network", "error", "timeout", "late"])
def test_a_finished_rename_is_said_to_be_saved_however_the_read_after_it_ends(hub, tmp_path, many_spools, end, editor):
    page = _drive_storage(hub, tmp_path, _end_script(end, r"""
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
save();
await until(() => release, "the read after the job");
const edit = async () => { const g = await openEdit("Dry shelf"); setField(g, "limit", "14"); };
if (__EDITOR__) await edit();
release();
await until(() => ["ok", "bad"].includes(footer().dataset.state) && text(footer()), "the end of the save");
await settled();
out.first = look();
out.draft = form() && form().elements.limit.value;
if (!__EDITOR__) await edit();
await submit(form());
await until(() => !form(), "the second edit");
await again();
""".replace("__EDITOR__", "true" if editor else "false")))
    first = page["first"]
    assert all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    assert first["state"] == "ok" and first["said"].startswith(T("settings_storage_saved")), first
    assert first["names"][1] == "PLA rack 1" and page["draft"] == ("14" if editor else None)
    if end == "late" and not editor:
        assert first["told"] == [] and not first["reload"] and first["dirty"] is None, first
        assert page["second"]["state"] == "ok" and page["second"]["sent"] == 1, page
        storage._cache = None
        assert storage.load().by_name("Dry shelf").limit == 14
        return
    assert first["told"] == [_behind(end)] and first["reload"], first
    assert first["dirty"] is None, "the saved list is marked as not saved"
    _check_refused_second_save(page)
    # what Reload the page does: the next save has the saved list as its base
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
out.names = names();
const f = await openEdit("Dry shelf");
setField(f, "limit", "14");
await submit(f);
await until(() => !form(), "the edit");
save();
await until(() => ["ok", "bad"].includes($("#set-storage > .group__foot .result").dataset.state), "the save");
out.state = $("#set-storage > .group__foot .result").dataset.state;
""")
    assert page["names"][1] == "PLA rack 1" and page["state"] == "ok"
    storage._cache = None
    assert storage.load().by_name("Dry shelf").limit == 14


@pytest.mark.parametrize("end", ["network", "late"])
def test_a_change_made_during_the_save_is_not_said_to_be_saved(hub, tmp_path, many_spools, end):
    page = _drive_storage(hub, tmp_path, _end_script(end, r"""
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
save();
await until(() => release, "the read after the job");
moveBtn("Overflow", "up").click();
release();
await until(() => told().length || footer().dataset.state === "bad", "the end of the save");
await settled();
out.first = look();
"""))
    first = page["first"]
    assert first["told"] == [_behind(end, "storage_last_saved")] and first["reload"], first
    assert first["state"] is None and first["dirty"] == "dirty", first
    assert first["names"][1] == "PLA rack 1" and first["names"][3] == "Overflow", "the newer change is lost"


def test_a_failed_read_after_a_rename_is_told_when_the_section_was_left(hub, tmp_path, many_spools):
    page = _drive_storage(hub, tmp_path, _end_script("network", r"""
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
save();
await until(() => release, "the read after the job");
location.hash = "#settings/general";
await settled();
release();
await until(() => told().length || footer().dataset.state === "bad", "the end of the save");
await settled();
out.first = look();
"""))
    first = page["first"]
    assert first["state"] is None and first["told"] == [_behind("network", "storage_last_saved")] and first["reload"], first
    assert first["dirty"] is None and first["names"][1] == "PLA rack 1", first


@pytest.mark.parametrize("end", ["network", "error", "timeout", "late"])
def test_an_import_is_said_to_be_saved_however_the_read_after_it_ends(hub, tmp_path, end):
    page = _drive_storage(hub, tmp_path, _end_script(end, IMPORT_ANNEX.rsplit("await until(", 1)[0] + r"""
await until(() => release, "the read after the import");
out.toast = [...document.querySelectorAll(".toast")].map(text).join(" ");
release();
await until(() => told().length || names().includes("Annex"), "the end of the import", 8000);
await settled();
out.first = look();
const g = await openEdit("Dry shelf");
setField(g, "limit", "14");
await submit(g);
await until(() => !form(), "the edit");
await again();
"""))
    assert storage.load().by_name("Annex") and page["toast"], page
    first = page["first"]
    if end == "late":
        assert first["names"] == START + ["Annex"] and first["told"] == [] and page["second"]["state"] == "ok", page
        return
    assert first["told"] == [_behind(end, "storage_import_saved")] and first["reload"] and first["state"] is None, first
    _check_refused_second_save(page)


# The questions about the running job, on the network side of the page's own transport: LOST names how the first ones end
# ("*" at the end: all later ones too), the rest reach the Hub. The pause between them and the timeout are shortened, and
# the page's clock is moved on by the time that a timeout really takes. SAVED names how the answer to the save itself is
# lost ("unsent": the Hub never gets the save), and `between` runs once before the first question ends.
JOB_QUESTIONS = r"""
let asked = 0, posts = 0, skew = 0, jobId, between = null;
const savedEnd = "__SAVED__";
const lost = __LOST__, always = lost.at(-1) === "*" && lost.at(-2);
const seen = new Set();
const realFetch = globalThis.fetch, realTimer = globalThis.setTimeout, realNow = Date.now;
Date.now = () => realNow() + skew;
let limit;                                 // the transport's own timeout of the request that is sent next
globalThis.setTimeout = (fn, ms, ...a) => {
  if (ms === 30000) limit = fn;
  return realTimer(fn, ms === 600 ? __PAUSE__ : ms, ...a);
};
const answer = (status, json) => new Response(JSON.stringify(json), { status, headers: { "Content-Type": "application/json" } });
const timedOut = (init, expire) => new Promise((_, no) => {
  init.signal.addEventListener("abort", () => { skew += 30000; no(new DOMException("aborted", "AbortError")); });
  realTimer(expire, 50);
});
const broken = (end) => new Response(end === "cut" ? '{"id": "' : "<!doctype html><title>Sign in to this network</title>",
  { status: 200, headers: { "Content-Type": end === "cut" ? "application/json" : "text/html" } });
const loseAnswer = async (end, url, init) => {      // the Hub does the work, then its answer is lost
  const expire = limit;
  if (end === "unsent") throw new TypeError("Failed to fetch");
  const reply = await realFetch(url, init);
  if (end === "network") throw new TypeError("Failed to fetch");
  if (end === "cut" || end === "html") return broken(end);
  return end === "timeout" ? timedOut(init, expire) : reply;
};
globalThis.fetch = async (url, init = {}) => {
  const at = new URL(url, location.href).pathname;
  if (at === "/setup/api/settings/storage" && init.method === "POST") {
    ++posts;
    jobId = JSON.parse(init.body).job_id;
    return loseAnswer(posts === 1 ? savedEnd : "", url, init);
  }
  if (at !== "/setup/api/settings/storage/job") return realFetch(url, init);
  if (between) { const run = between; between = null; await run(); }
  const end = asked >= lost.length - (always ? 2 : 0) && always || lost[asked] || "answered";
  ++asked;
  if (footer().dataset.state === "run") seen.add(text(footer()));
  if (end === "network") throw new TypeError("Failed to fetch");
  if (end === "timeout") return timedOut(init, limit);
  if (end === "cut" || end === "html") return broken(end);
  if (end === "running") return answer(200, { id: jobId, state: "running" });
  if (end === "signed out") return answer(401, { error: "login_required", login_required: true });   // the Hub's answer without a session
  if (end === "401") return answer(401, { error: "enter the code", field: "code" });
  if (typeof end === "string" && /^[45]/.test(end)) return answer(+end, { error: "answer " + end });
  return realFetch(url, init);
};
"""

RENAME = r"""
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
save();
await until(() => ["ok", "bad", "warn"].includes(footer().dataset.state) && text(footer()), "the end of the save");
await settled();
out.first = look(); out.asked = asked; out.posts = posts; out.seen = [...seen]; out.lock = SW.lock.state;
"""    # renames Rack 1 and reads how the page ends that save

EDIT_AGAIN = r"""
const g = await openEdit("Dry shelf");
setField(g, "limit", "14");
await submit(g);
await until(() => !form(), "the second edit");
await again();
await settled();
out.total = posts;
"""    # a further change and a second save without a reload


def _job_script(lost, body, pause=600, saved=""):
    script = (JOB_QUESTIONS + SAID + body).replace("__LOST__", json.dumps(lost)).replace("__PAUSE__", str(pause)).replace("__SAVED__", saved)
    return CHECK_STORAGE_SAVE + script.replace("__RELOAD__", T("restart_reload"))


def _check_no_second_save(page):
    """The draft stays, and the page sends no second list."""
    second = page["second"]
    assert page["posts"] == page["total"] == 1 and second["sent"] == 0, page
    assert second["state"] == "bad" and T("storage_result_unknown") in second["said"], second
    assert second["reload"] and second["dirty"] == "dirty" and second["limit"] == 14, second


def _check_not_known(page, many_spools):
    """No second save, and a page that is read again has the list that the job really saved."""
    _check_no_second_save(page)
    assert all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    storage._cache = None
    assert storage.load().by_name("PLA rack 1") and storage.load().by_name("Dry shelf").limit == 10


@pytest.mark.parametrize("lost", [["network"], ["timeout"], ["500"], ["503"], ["cut"], ["html"], ["network", "timeout", "502", "network", "504"]],
                         ids=lambda x: "-".join(x))
def test_a_lost_question_about_the_job_does_not_end_the_save(hub, tmp_path, many_spools, lost):
    page = _drive_storage(hub, tmp_path, _job_script(lost, RENAME + EDIT_AGAIN))
    first = page["first"]
    assert first["state"] == "ok" and first["said"].startswith(T("settings_storage_saved")) and first["dirty"] is None, first
    assert page["posts"] == 1 and page["asked"] > len(lost), page
    assert any(T("storage_job_waiting") in s for s in page["seen"]), "the page did not say that it waits for the Hub"
    assert page["second"]["state"] == "ok" and page["second"]["sent"] == 1, page
    storage._cache = None
    assert storage.load().by_name("PLA rack 1") and storage.load().by_name("Dry shelf").limit == 14


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_a_hub_restarted_during_the_job(hub, tmp_path, many_spools, monkeypatch, finished):
    """A new Hub process has no job in memory; only the recorded plan of an unfinished rename is left."""
    import time

    from spoolwarden import storage_api
    from spoolwarden.inventory_client import InventoryError

    real_state, real_patch, restarted, moved = storage_api.job_state, many_spools.patch, [], []

    def state():
        if not restarted:
            restarted.append(1)
            for _ in range(200):
                if real_state()["state"] != "running":
                    break
                time.sleep(0.05)
            storage_api._job = None
        return real_state()

    def patch(path, body):
        if not finished and not restarted and len(moved) == 20:
            raise InventoryError("down", 500)
        moved.append(path)
        return real_patch(path, body)

    monkeypatch.setattr(storage_api, "job_state", state)
    monkeypatch.setattr(many_spools, "patch", patch, raising=False)
    page = _drive_storage(hub, tmp_path, _job_script(["network", "network"], RENAME + EDIT_AGAIN))
    first = page["first"]
    assert page["posts"] == 1 and first["dirty"] == "dirty", page
    assert first["state"] == "warn" and T("storage_result_unknown") in first["said"] and first["reload"], first
    if finished:
        _check_not_known(page, many_spools)
        return
    # the recorded plan does not say whose save it was, but the rename is not finished, and the page says that too
    assert storage_api.say("storage_error_rename_unfinished") in first["said"], first
    _check_no_second_save(page)
    assert [s["location"] for s in many_spools.spools].count("Rack 1") == 25
    # after the reload the list has the new name, so a notice says that spools still have the old one; a save finishes both
    page = _drive_storage(hub, tmp_path, _job_script([], """
const notice = () => text($('#set-storage [data-notice="rename_unfinished"]'));
out.reloaded = { names: names(), notice: notice() };
""" + EDIT_AGAIN + "out.after = notice();"))
    assert page["reloaded"]["names"][1] == "PLA rack 1", page
    assert page["reloaded"]["notice"] == f"{T('storage_error_rename_unfinished')} {T('storage_fix_rename_unfinished')}", page
    assert page["after"] is None, page
    assert page["second"]["sent"] == 1 and page["second"]["state"] == "ok", page
    assert all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    storage._cache = None
    assert storage.load().by_name("PLA rack 1") and storage.load().by_name("Dry shelf").limit == 14


@pytest.mark.parametrize("end,most", [("network", 400), ("500", 400), ("timeout", 9), ("running", 400)])
def test_the_page_stops_asking_and_says_that_the_result_is_not_known(hub, tmp_path, many_spools, end, most):
    """`most`: the questions that fit in the page's four minutes; one that times out takes 30 s of them."""
    page = _drive_storage(hub, tmp_path, _job_script([end, "*"], RENAME + EDIT_AGAIN, pause=0))
    first = page["first"]
    assert first["state"] == "warn" and first["reload"] and first["dirty"] == "dirty", first
    assert T("storage_job_waited" if end == "running" else "storage_result_unknown") in first["said"], first
    assert 1 < page["asked"] <= most, page
    _check_not_known(page, many_spools)


@pytest.mark.parametrize("status", ["401", "signed out", "403", "404"])
def test_a_refused_question_about_the_job_ends_at_once_and_sends_nothing_again(hub, tmp_path, many_spools, status):
    page = _drive_storage(hub, tmp_path, _job_script([status], RENAME + r"""
out.dialog = !!$("dialog[open]");
if (SW.lock.state === "locked") { await unlock(); await settled(); }
""" + EDIT_AGAIN))
    first = page["first"]
    assert page["asked"] == 1 and first["state"] == "bad" and first["reload"], page
    said = {"401": "Enter the code", "signed out": T("ent_signin_session_expired")}.get(status, f"Answer {status}")
    assert first["said"].startswith(said) and "login_required" not in first["said"].lower(), first
    assert T("storage_result_unknown") in first["said"] and not page["dialog"], page
    assert (page["lock"] == "locked") == (status == "401"), page
    _check_not_known(page, many_spools)


# A second client, on the same Hub, while the page has lost contact: it renames Rack 1 (or what it is called now) to B rack.
OTHER_CLIENT = r"""
const jobEnd = async () => {
  for (;;) {
    const j = await (await realFetch("/setup/api/settings/storage/job")).json();
    if (j.state !== "running") return j.state;
    await sleep(50);
  }
};
between = async () => {
  out.own = await jobEnd();
  const keys = ["id", "name", "type", "limit", "count", "fill", "materials", "overflow", "default_overflow", "sealed"];
  const rows = (await (await realFetch("/setup/api/settings/storage")).json()).locations.map(r => Object.fromEntries(keys.map(k => [k, r[k]])));
  const r = await realFetch("/setup/api/settings/storage", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
    code: SW.lock.code, base_locations: rows, locations: rows.map((x, i) => i === 1 ? { ...x, name: "B rack" } : x) }) });
  out.otherSaved = (await r.json()).saved;
  out.other = await jobEnd();
};
"""


@pytest.mark.parametrize("failing", [0, 1], ids=["own job failed", "other job failed"])
def test_the_end_of_another_clients_job_is_not_taken_for_the_pages_own(hub, tmp_path, many_spools, monkeypatch, failing):
    import threading

    from spoolwarden.inventory_client import InventoryError

    real_get, jobs = many_spools.get, []

    def get(path):
        job = threading.current_thread()
        if job.name == "storage-rename":
            if job not in jobs:
                jobs.append(job)
            if jobs.index(job) == failing:           # before anything is recorded or moved
                raise InventoryError("down", 500)
        return real_get(path)

    monkeypatch.setattr(many_spools, "get", get, raising=False)
    page = _drive_storage(hub, tmp_path, _job_script(["network", "network"], OTHER_CLIENT + RENAME + EDIT_AGAIN))
    assert [page["own"], page["otherSaved"], page["other"]] == (["failed", False, "done"] if failing == 0 else ["done", False, "failed"]), page
    first = page["first"]
    assert first["state"] == "warn" and first["said"].startswith(T("storage_result_unknown")) and first["reload"], first
    assert first["dirty"] == "dirty" and first["names"][1] == "PLA rack 1", "the page dropped its own change"
    _check_no_second_save(page)


LOST_SAVES = ["network", "timeout", "cut", "html"]      # how the answer to a save gets lost after the Hub has taken it


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "failed"])
@pytest.mark.parametrize("saved", LOST_SAVES)
def test_a_lost_answer_to_the_save_ends_as_its_job_ends(hub, tmp_path, many_spools, saved, finished):
    from spoolwarden.inventory_client import InventoryError

    def stop(path, body):
        raise InventoryError("down", 500)

    if not finished:
        many_spools.patch = stop
    page = _drive_storage(hub, tmp_path, _job_script(["network"], RENAME + (EDIT_AGAIN if finished else ""), saved=saved))
    first = page["first"]
    assert page["posts"] == 1 and any(T("storage_job_waiting") in s for s in page["seen"]), page
    if not finished:
        assert first["state"] == "bad" and "The inventory service may be down." in first["said"] and first["dirty"] == "dirty", first
        return
    assert first["state"] == "ok" and first["said"].startswith(T("settings_storage_saved")) and first["dirty"] is None, first
    assert page["second"]["state"] == "ok" and page["second"]["sent"] == 1, page


@pytest.mark.parametrize("saved", [*LOST_SAVES, "unsent"])
def test_a_lost_answer_to_a_save_without_a_job_is_not_known(hub, tmp_path, stock, saved):
    page = _drive_storage(hub, tmp_path, _job_script([], RENAME.replace("Rack 1", "Overflow").replace("PLA rack 1", "Spare") + EDIT_AGAIN, saved=saved))
    first = page["first"]
    assert first["state"] == "warn" and first["said"].startswith(T("storage_result_unknown")) and first["reload"], first
    assert first["dirty"] == "dirty", first
    _check_no_second_save(page)
    storage._cache = None
    assert bool(storage.load().by_name("Spare")) == (saved != "unsent")


# The answer to the import itself is lost after the Hub has done it.
LOSE_IMPORT = r"""
const sendImport = globalThis.fetch;
globalThis.fetch = async (url, init = {}) => {
  if (!String(url).includes("import/locations?dry_run=0")) return sendImport(url, init);
  return loseAnswer("__IMPORT__", url, init);
};
"""


@pytest.mark.parametrize("lost", LOST_SAVES)
def test_a_lost_answer_to_an_import_is_not_known(hub, tmp_path, lost):
    page = _drive_storage(hub, tmp_path, _job_script([], LOSE_IMPORT.replace("__IMPORT__", lost) + IMPORT_ANNEX.rsplit("await until(", 1)[0] + r"""
await until(() => told().length || text($("#csv-import-locations .field__error")), "the end of the import");
await settled();
out.drawer = !!$("#csv-import-locations");
out.first = look();
""" + EDIT_AGAIN))
    first = page["first"]
    assert first["told"] == [T("storage_import_unknown")] and first["reload"] and not page["drawer"], page
    assert page["second"]["sent"] == 0 and T("storage_import_unknown") in page["second"]["said"], page
    storage._cache = None
    assert storage.load().by_name("Annex")


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "failed"])
def test_an_import_during_a_save_is_told_after_the_save(hub, tmp_path, many_spools, monkeypatch, finished):
    """While the page waits for the end of its save, a notice that the last change is saved would contradict the footer."""
    import threading

    from spoolwarden.inventory_client import InventoryError

    real_get = many_spools.get

    def get(path):
        if not finished and threading.current_thread().name == "storage-rename":
            raise InventoryError("down", 500)
        return real_get(path)

    monkeypatch.setattr(many_spools, "get", get, raising=False)
    page = _drive_storage(hub, tmp_path, _job_script([], OTHER_CLIENT.split("between = ", 1)[0] + r"""
let imported, waits;
const hold = async () => {                  // the second question stays open until the import is done
  waits = true;
  await new Promise(resolve => { imported = resolve; });
  throw new TypeError("Failed to fetch");
};
between = async () => {                     // the first one is lost, so the page says that it waits
  await jobEnd();
  between = hold;
  throw new TypeError("Failed to fetch");
};
const f = await openEdit("Rack 1");
setField(f, "name", "PLA rack 1");
await submit(f);
await until(() => !form(), "the new name");
save();
await until(() => waits, "the second question");
""" + IMPORT_ANNEX.rsplit("await until(", 1)[0] + r"""
await until(() => document.querySelector(".toast"), "the import");
await settled();
out.during = { told: told(), state: footer().dataset.state };
imported();
await until(() => footer().dataset.state !== "run" && text(footer()), "the end of the save");
await settled();
out.first = look();
"""))
    assert page["during"] == {"told": [], "state": "run"}, page
    first = page["first"]
    if finished:
        assert first["state"] == "ok" and first["told"] == [] and first["dirty"] is None, first
        assert first["names"][1] == "PLA rack 1" and first["names"][-1] == "Annex", first
        return
    assert first["state"] == "bad" and first["told"] == [_behind("late", "storage_import_saved")], first
    assert first["reload"] and first["dirty"] == "dirty" and first["names"][1] == "PLA rack 1", first


def test_one_save_without_a_change_finishes_an_interrupted_rename(hub, tmp_path, many_spools, monkeypatch):
    """What the notice asks for: the rename stopped part-way, the page is opened again, and Save is all it takes."""
    from spoolwarden import storage_api
    from spoolwarden.inventory_client import InventoryError

    real_patch, moved = many_spools.patch, []

    def patch(path, body):
        if len(moved) == 20:
            raise InventoryError("down", 500)
        moved.append(path)
        real_patch(path, body)

    many_spools.patch = patch
    rows = storage_api.current_view(many_spools)["locations"]
    rows[1]["name"] = "PLA rack 1"
    assert storage_api.save(many_spools, {"locations": rows})["saved"] is False
    assert storage_api._lock.acquire(timeout=10)                       # the job has ended
    storage_api._lock.release()
    monkeypatch.setattr(storage_api, "_job", None)                     # and the Hub was started again
    many_spools.patch = real_patch
    assert [s["location"] for s in many_spools.spools].count("Rack 1") == 25
    page = _drive_storage(hub, tmp_path, _job_script([], r"""
const notice = () => text($('#set-storage [data-notice="rename_unfinished"]'));
const press = async () => {
  SW.result(footer(), null);
  save();
  await until(() => footer().dataset.state && footer().dataset.state !== "run" && text(footer()), "the end of the save");
  await settled();
  return { ...look(), notice: notice(), posts };
};
out.before = { notice: notice(), dirty: dirty().form };
out.first = await press();
out.second = await press();
"""))
    assert page["before"]["notice"].startswith(T("storage_error_rename_unfinished")) and page["before"]["dirty"] is None, page
    first, second = page["first"], page["second"]
    assert first["posts"] == 1 and first["state"] == "ok" and "Renamed Rack 1 to PLA rack 1. 45 spools updated." in first["said"], first
    assert first["notice"] is None and first["names"][1] == "PLA rack 1", first
    assert all(s["location"] == "PLA rack 1" for s in many_spools.spools)
    assert second["posts"] == 1 and second["state"] == "neutral" and second["said"].startswith(T("common_nothing_changed")), second


def test_other_forms_still_say_that_nothing_changed(hub, tmp_path):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
let posts = 0;
const realFetch = globalThis.fetch;
globalThis.fetch = (url, init = {}) => { if (init.method === "POST") ++posts; return realFetch(url, init); };
out.said = {};
for (const id of ["general", "alerts", "storage"]) {
  location.hash = "#settings/" + id;
  const foot = () => $(`#set-${id} > .group__foot .result`);
  await until(() => foot(), "the group " + id);
  $(`#set-${id} > .group__foot [type=submit]`).click();
  await until(() => foot().dataset.state && text(foot()), "the answer of " + id);
  out.said[id] = [foot().dataset.state, text(foot())];
}
out.posts = posts;
""")
    assert list(page["said"]) == ["general", "alerts", "storage"] and page["posts"] == 0, page
    assert all(state == "neutral" and said.startswith(T("common_nothing_changed")) for state, said in page["said"].values()), page
