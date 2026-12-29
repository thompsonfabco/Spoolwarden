"""RTA-X0348. The field form in Setup: it sends only what was changed, says when a save is not known, and shows the newest
stored list, whatever the order of the answers."""
import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# A stored list per entity with the Hub's rules; window.failRead and window.failSave replace one answer.
ARM = """
const root = "/setup/api/inventory/fields/";
const data = window.stored = {}, events = window.events = [];
for (const e of ["spool", "filament", "vendor"]) {
  data[e] = [{ key: e + "_fixture", name: "Only " + e, field_type: "text", order: 7 }];
  window.__fake["GET " + root + e] = () => {
    const fail = e === "spool" && window.failRead && window.failRead();
    return fail ? { status: 503, json: { error: "Old list unavailable" } } : { json: { fields: structuredClone(data[e]) } };
  };
}
data.spool.push({ key: "bay_index", name: "Bay number", field_type: "integer", order: 8 });
const save = (key) => (call) => {
  const { code, ...body } = JSON.parse(call.body), have = data.spool.find((f) => f.key === key);
  events.push([key, body]);
  const told = window.failSave && window.failSave(key, body);
  if (told) return told;
  if (body.field_type && have) return { status: 409, json: { error: "exists", code: "field_exists" } };
  if (have) Object.assign(have, body); else data.spool.push({ key, order: 0, ...body });
  return window.noList ? { json: { fields: null, saved: { key } } } : { json: { fields: structuredClone(data.spool) } };
};
for (const key of ["spool_fixture", "bay_index", "batch"]) window.__fake["POST " + root + "spool/" + key] = save(key);
"""

# Opens the form unlocked, with readers of what a person sees.
OPEN = """
await pageUp();
await unlockWithCode();
const READ = "GET /setup/api/inventory/fields/spool", POST = "POST /setup/api/inventory/fields/spool/";
const area = () => $('#inv-fields [data-entity="spool"]');
const rows = () => $$("li", area()).map((x) => x.innerText.trim());
const input = (p) => $('[name="spool_' + p + '"]');
const draft = () => ["key", "name", "type", "order"].map((p) => input(p).value);
const note = () => ({ kind: $(".result", area()).dataset.state, text: $(".result__text", area())?.textContent });
const button = $$.bind(null, '[data-action="save-field-spool"]');
const saveNow = () => { const b = button()[0]; b.focus(); b.click(); };
const usable = () => button()[0].getAttribute("aria-disabled") !== "true";
const refresh = () => $('[data-action="read-fields-spool"]');
const edit = (name) => btnIn($$("li", area()).find((x) => x.innerText.includes(name)), T("common_edit")).click();
const fill = (o) => { for (const [p, v] of Object.entries(o)) typeInto(input(p), v); };
const settled = (kind) => until(() => note().kind === kind && note().text, "the result " + kind);
const snap = () => ({ rows: rows(), draft: draft(), note: note(), usable: usable(), refresh: !!refresh() && !refresh().hidden });
"""
# The form with the stored fields on the page.
READY = OPEN + """
location.hash = "#settings/inventory";
await until(() => area() && rows().length === 2, "the stored fields");
"""
BATCH = 'fill({ key: "batch", name: "Batch", type: "text", order: "4" });'      # the form filled in for a new field


def test_a_change_sends_only_what_was_changed(hub, tmp_path):  # noqa: F811
    """Another editor changes the other part while the form is open; both changes stay."""
    got = drive(hub, tmp_path, "parts", READY + """
edit("Only spool");
fill({ name: "Rack" });
stored.spool[0].order = 3;
saveNow(); await settled("ok");
const renamed = structuredClone(stored.spool[0]);
saveNow(); await until(() => note().text === T("common_nothing_changed"), "nothing to send");
stored.spool[0].name = "Shelf";
fill({ order: "5" });
saveNow(); await until(() => events.length === 2 && note().text === T("common_saved"), "the order");
return { events, renamed, last: stored.spool[0], rows: rows() };
""", arm=ARM)
    assert got["events"] == [["spool_fixture", {"name": "Rack"}], ["spool_fixture", {"order": 5}]]
    assert (got["renamed"]["name"], got["renamed"]["order"]) == ("Rack", 3)
    assert (got["last"]["name"], got["last"]["order"]) == ("Shelf", 5) and got["rows"][0].startswith("Shelf")


def test_an_add_of_a_stored_key_shows_the_stored_field(hub, tmp_path):  # noqa: F811
    got = drive(hub, tmp_path, "exists", READY + BATCH + """
stored.spool.push({ key: "batch", name: "Lot", field_type: "choice", order: 2 });
saveNow(); await settled("bad");
return { events, ...snap() };
""", arm=ARM)
    assert got["events"] == [["batch", {"name": "Batch", "order": 4, "field_type": "text"}]]
    assert got["note"]["text"] == T("inv_fields_exists").replace("{key}", "batch") + " " + T(
        "inv_fields_stored", name="Lot", type=T("inventory_type_choice"), order=2)
    assert got["draft"] == ["batch", "Batch", "text", "4"] and len(got["rows"]) == 3 and got["usable"]


@pytest.mark.parametrize("kind", ["uncertain", "lost", "broken"])
@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not-stored"])
def test_a_save_with_an_unknown_result_is_looked_up_first(hub, tmp_path, kind, stored):  # noqa: F811
    answer = {"uncertain": '{ status: 503, json: { error: "not confirmed", code: "save_uncertain" } }',
              "lost": "{ reject: true }", "broken": "{ opaque: true }"}[kind]
    got = drive(hub, tmp_path, "unsure", READY + BATCH + """
let reads = 0;
window.failRead = () => ++reads === 1;
saveNow(); await settled("bad");
const first = snap();
button()[0].click(); await sleep(200);
const sent = events.length;
refresh().click(); await until(() => usable(), "the list read again"); await until(() => note().text && !note().text.includes("Old list"), "the stored field");
return { first, sent, then: snap() };
""", arm=ARM + f"""
window.failSave = (key, body) => {{ {'data.spool.push({ key, ...body });' if stored else ''} return {answer}; }};
""")
    unsure = T("inv_fields_unsure") + " "
    assert got["first"]["note"] == {"kind": "bad", "text": unsure + "Old list unavailable."}
    assert got["first"]["refresh"] and not got["first"]["usable"] and got["sent"] == 1      # no write before the read
    said = T("inv_fields_stored", name="Batch", type=T("inventory_type_text"), order=4) if stored else T("inv_fields_not_stored").replace("{key}", "batch")
    assert got["then"]["note"]["text"] == unsure + said and not got["then"]["refresh"]
    assert len(got["then"]["rows"]) == (3 if stored else 2)
    assert got["first"]["draft"] == got["then"]["draft"] == ["batch", "Batch", "text", "4"]


def test_a_save_without_a_list_is_saved(hub, tmp_path):  # noqa: F811
    got = drive(hub, tmp_path, "nolist", READY + BATCH + """
window.noList = true;
let reads = 0;
window.failRead = () => ++reads === 1;
saveNow(); await settled("bad");
const first = snap();
refresh().click(); await settled("ok");
return { first, then: snap(), sent: events.length };
""", arm=ARM)
    assert got["first"]["note"]["text"] == T("inventory_saved_refresh_failed") and not got["first"]["usable"]
    assert got["then"]["note"]["text"].startswith(T("common_saved")) and len(got["then"]["rows"]) == 3 and got["sent"] == 1


@pytest.mark.parametrize("refused", [False, True], ids=["late-success", "late-refusal"])
def test_one_save_at_a_time_and_the_draft_stays(hub, tmp_path, refused):  # noqa: F811
    """While a save is on its way a second one cannot start; a new draft in the form is kept and not mixed into it."""
    got = drive(hub, tmp_path, "order", READY + """
edit("Only spool"); fill({ name: "First label" });
const held = window.__hold[POST + "spool_fixture"] = [];
saveNow(); await until(() => held[0], "the held save"); delete window.__hold[POST + "spool_fixture"];
const during = snap();
edit("Bay number"); fill({ name: "Bay draft" });
button()[0].click(); await sleep(300);
const sent = events.length;
held[0](); await settled(REFUSED ? "bad" : "ok");
const late = snap(), focus = document.activeElement.name;
saveNow(); await until(() => events.length === 2 && note().text === T("common_saved"), "the second save");
return { during, sent, late, focus, events, last: snap(), stored: stored.spool.map((f) => f.name) };
""".replace("REFUSED", str(refused).lower()), arm=ARM + (
        'let first = true;\nwindow.failSave = () => { const f = first; first = false; return f && { status: 400, json: { error: "Refused", code: "bad_field" } }; };'
        if refused else ""))
    assert not got["during"]["usable"] and got["sent"] == 1 and got["late"]["usable"]
    assert got["late"]["draft"] == ["bay_index", "Bay draft", "integer", "8"] and got["focus"] == "spool_name"
    assert got["events"] == [["spool_fixture", {"name": "First label"}], ["bay_index", {"name": "Bay draft"}]]
    assert got["stored"] == ["Only spool" if refused else "First label", "Bay draft"]
    assert [r.split(" ·")[0] for r in got["last"]["rows"]] == got["stored"]


@pytest.mark.parametrize("failure", [False, True], ids=["old-list", "old-error"])
def test_an_older_list_does_not_replace_a_newer_one(hub, tmp_path, failure):  # noqa: F811
    got = drive(hub, tmp_path, "late", OPEN + """
location.hash = "#settings/inventory";
const release = await until(() => window.__hold[READ][0], "the held first list"); delete window.__hold[READ];
fill({ key: "batch", name: "Batch", type: "text", order: "4" });
saveNow(); await settled("ok");
const saved = snap();
release(); await sleep(600);
return { saved, late: snap() };
""", arm=ARM + f"""
window.__hold["GET " + root + "spool"] = [];
let reads = 0;
window.failRead = () => ++reads === 1 && {str(failure).lower()};
""")
    assert len(got["saved"]["rows"]) == 3 and got["saved"]["note"]["text"] == T("common_saved")
    assert got["late"] == got["saved"]


def test_the_form_is_compared_with_the_field_the_page_shows_as_stored(hub, tmp_path):  # noqa: F811
    """The answer of a stored rename is lost; after the look-up the old name can be typed again and is sent."""
    got = drive(hub, tmp_path, "again", READY + """
edit("Only spool"); fill({ name: "Rack" });
saveNow(); await until(() => usable() && note().kind === "bad" && note().text, "the stored field");
const looked = snap();
saveNow(); await until(() => note().text === T("common_nothing_changed"), "nothing to send");
fill({ name: "Only spool" });
saveNow(); await settled("ok"); await until(() => note().text === T("common_saved") || note().text === T("common_nothing_changed"), "the answer");
return { looked, events, last: snap(), stored: stored.spool[0] };
""", arm=ARM + """
window.failSave = (key, body) => { if (events.length > 1) return; Object.assign(data.spool[0], body); return { reject: true }; };
""")
    assert got["looked"]["note"]["text"] == T("inv_fields_unsure") + " " + T(
        "inv_fields_stored", name="Rack", type=T("inventory_type_text"), order=7)
    assert got["events"] == [["spool_fixture", {"name": "Rack"}], ["spool_fixture", {"name": "Only spool"}]]
    assert got["stored"]["name"] == "Only spool" and got["last"]["note"]["text"] == T("common_saved")


def test_the_form_follows_a_rename_by_another_editor(hub, tmp_path):  # noqa: F811
    """A new list moves the parts nobody typed in to what is stored; a typed part stays, and typing the old name sends it."""
    got = drive(hub, tmp_path, "follow", READY + """
const saved = async (n) => { saveNow(); await until(() => events.length === n && note().text === T("common_saved"), "save " + n); };
edit("Only spool"); fill({ order: "3" });
stored.spool[0].name = "Shelf";
await saved(1);
const followed = snap();
saveNow(); await until(() => note().text === T("common_nothing_changed"), "nothing to send");
fill({ name: "Only spool" });
await saved(2);
edit("Only spool"); fill({ name: "Draft" });
const held = window.__hold[POST + "spool_fixture"] = [];
fill({ order: "4" }); stored.spool[0].name = "Other";
saveNow(); await until(() => held[0], "the held save"); delete window.__hold[POST + "spool_fixture"];
fill({ name: "Later draft" });
held[0](); await until(() => events.length === 3 && note().text === T("common_saved"), "the held save's answer");
return { followed, events, last: snap() };
""", arm=ARM)
    assert got["followed"]["draft"] == ["spool_fixture", "Shelf", "text", "3"] and got["followed"]["rows"][0].startswith("Shelf")
    assert got["events"] == [["spool_fixture", {"order": 3}], ["spool_fixture", {"name": "Only spool"}],
                             ["spool_fixture", {"name": "Draft", "order": 4}]]
    assert got["last"]["draft"] == ["spool_fixture", "Later draft", "text", "4"]


def test_the_answer_of_an_older_refresh_does_not_touch_a_newer_save(hub, tmp_path):  # noqa: F811
    """Refresh pressed twice: the first list answers the open save, and the second one comes after another save."""
    got = drive(hub, tmp_path, "twice", READY + BATCH + """
let refuse = true;
window.failRead = () => refuse;
saveNow(); await settled("bad"); await until(() => !refresh().hidden, "Refresh");
refuse = false;
const held = window.__hold[READ] = [];
refresh().click(); refresh().click(); await until(() => held.length === 2, "both reads");
held[0](); await until(() => usable(), "the first list"); const first = snap();
delete window.__hold[READ]; window.failSave = null;
edit("Batch"); fill({ order: "9" }); saveNow(); await until(() => events.length === 2 && note().text === T("common_saved"), "the newer save");
const saved = snap();
held[1](); await sleep(600);
return { first, saved, late: snap() };
""", arm=ARM + """
window.failSave = (key, body) => { data.spool.push({ key, ...body }); return { reject: true }; };
""")
    assert got["first"]["usable"] and got["first"]["note"]["text"].startswith(T("inv_fields_unsure"))
    assert got["late"] == got["saved"] and got["saved"]["note"]["text"] == T("common_saved")


@pytest.mark.parametrize("fails", [False, True], ids=["answered", "refused"])
def test_a_plain_refresh_from_before_a_save_leaves_its_message(hub, tmp_path, fails):  # noqa: F811
    got = drive(hub, tmp_path, "plain", OPEN + """
let refuse = true;
window.failRead = () => refuse;
location.hash = "#settings/inventory";
await until(() => area() && refresh() && !refresh().hidden && note().kind === "bad", "the failed first list");
refuse = FAILS;
const held = window.__hold[READ] = [];
refresh().click(); await until(() => held[0], "the held read"); delete window.__hold[READ];
window.failSave = () => ({ status: 400, json: { error: "Not a good name" } });
fill({ key: "batch", name: "Batch", type: "text", order: "4" });
saveNow(); await until(() => (note().text || "").startsWith("Not a good name"), "the refusal");
const refused = note();
held[0](); await sleep(600);
return { refused, late: note() };
""".replace("FAILS", str(fails).lower()), arm=ARM)
    assert got["late"] == got["refused"]


@pytest.mark.parametrize("result", ["unsure", "no-list"])
def test_a_late_first_list_is_not_the_look_up(hub, tmp_path, result):  # noqa: F811
    """The first list was asked for before the save: it neither hides Refresh nor stands in for the list after the save."""
    got = drive(hub, tmp_path, "first", OPEN + """
location.hash = "#settings/inventory";
const release = await until(() => window.__hold[READ][0], "the held first list"); delete window.__hold[READ];
fill({ key: "batch", name: "Batch", type: "text", order: "4" });
let refuse = true;
window.failRead = () => refuse;
saveNow(); await settled("bad"); await until(() => refresh() && !refresh().hidden, "Refresh");
const failed = snap();
release(); await sleep(600);
const late = snap();
refuse = false;
refresh().click(); await until(() => usable(), "Save after the list was read");
return { failed, late, then: snap(), sent: events.length };
""", arm=ARM + """
window.__hold["GET " + root + "spool"] = [];
""" + ("window.noList = true;" if result == "no-list" else """
window.failSave = (key, body) => { data.spool.push({ key, ...body }); return { reject: true }; };
"""))
    assert not got["failed"]["usable"] and got["failed"]["refresh"]
    assert got["late"] == got["failed"]
    assert len(got["then"]["rows"]) == 3 and not got["then"]["refresh"] and got["sent"] == 1
    assert got["then"]["draft"] == ["batch", "Batch", "text", "4"]
