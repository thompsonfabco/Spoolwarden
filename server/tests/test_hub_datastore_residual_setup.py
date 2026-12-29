"""Storage counts can fail independently of the saved list and its editor."""

import pytest

from spoolwarden import datastore_mode as dm, storage, storage_api
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from test_hub_storage_locations import CHECK_STORAGE_SAVE, START, _drive_storage, stock  # noqa: F401


def test_storage_counts_refusal_keeps_the_editor_and_save_result(hub, stock, tmp_path, monkeypatch):
    refusal = dm.DatastoreRefused("sealed_source", "/private/store")

    def refused(sm):
        raise refusal

    monkeypatch.setattr(storage_api, "taken_or_unknown", refused)
    page = _drive_storage(hub, tmp_path, r"""
const notice = () => text($('#set-storage .banner--bad[data-notice="datastore_refused"]'));
out.notice = notice();
out.names = names();
out.full = cells("Rack 1").full;
out.title = $('[data-col="full"] .storage__text', rowOf("Rack 1")).title;
out.outage = !!$('#set-storage [data-notice="spoolman_unreachable"]');
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
moveBtn("Rack 1", "up").click();
await settled();
out.preview = notice();
$("#set-storage [type=submit]").click();
await until(() => text($("#set-storage .group__foot .result__text"))?.startsWith("Storage locations saved"), "saved list");
out.saved = notice();
out.first = names()[0];
""")
    assert page["names"] == START and page["first"] == "Rack 1"
    assert page["full"] == T("status_failed") and not page["outage"]
    assert page["title"] == dm.REASONS[refusal.reason]
    for stage in ("notice", "preview", "saved"):
        assert refusal.reason in page[stage] and refusal.action in page[stage]
        assert dm.REASONS[refusal.reason] in page[stage] and "/private/store" not in page[stage]


def test_save_reports_refused_counts_even_if_quiet_reload_fails(hub, stock, tmp_path, monkeypatch):
    refusal = dm.DatastoreRefused("sealed_source", "/private/store")
    original = storage_api.display_view
    saved = reload_attempted = False

    def display(sm, st=None):
        nonlocal saved, reload_attempted
        if st is not None:
            saved = True
            return {**storage_api.view(st, None), "counts_refusal": dm.refusal_fields(refusal)}
        if saved:
            reload_attempted = True
            raise refusal
        return original(sm)

    monkeypatch.setattr(storage_api, "display_view", display)
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
out.before = cells("Rack 1").full;
moveBtn("Rack 1", "up").click();
await settled();
$("#set-storage [type=submit]").click();
await until(() => $('#set-storage .group__foot .result[data-state="ok"]'), "successful save");
await settled();
out.savedText = text($("#set-storage .group__foot .result__text"));
out.notice = text($('#set-storage .banner--bad[data-notice="datastore_refused"]'));
out.full = cells("Rack 1").full;
out.first = names()[0];
""")
    assert saved and reload_attempted
    assert page["savedText"].startswith(T("settings_storage_saved"))
    assert page["before"] == "18 of 20 spools" and page["full"] == T("status_failed")
    assert page["first"] == "Rack 1"
    assert refusal.reason in page["notice"] and refusal.action in page["notice"]


@pytest.mark.parametrize("action", ["stay", "edit", "lock", "navigate"])
def test_storage_save_result_belongs_to_current_form(hub, stock, tmp_path, action):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
const action = "__ACTION__";
const footer = () => $("#set-storage .group__foot .result");
const success = () => footer()?.dataset.state === "ok";
let release;
out.posts = 0;
globalThis.api = async (url, body) => {
  if (url === path && body) out.posts++;
  const response = await read(url, body);
  if (url === path && body) out.written = response.saved;
  if (url === path && !body && out.written && !release)
    await new Promise(resolve => { release = resolve; });
  return response;
};
await editLimit();
const button = $("#set-storage [type=submit]");
button.focus();
button.click();
await until(() => release, "pending storage refresh");
const mounted = $("#set-storage");
out.focus = document.activeElement === $(".group__title", mounted);
out.initial = await until(() => text($(".result__text", footer())), "mounted acknowledgement");
if (action === "edit") {
  const f = await openEdit("Rack 1");
  setField(f, "limit", "28");
  await submit(f);
  await until(() => !form(), "newer draft");
} else if (action === "lock") {
  SW.setLock("locked");
  SW.setLock("unlocked", { code: "__CODE__" });
} else if (action === "navigate") {
  location.hash = "#settings/general";
  await sleep(150);
}
release();
await settled();
out.ok = success();
out.replaced = $("#set-storage") !== mounted;
if (action === "edit") {
  out.draft = JSON.parse(mounted.elements.locations.value).find(r => r.name === "Rack 1").limit;
  out.dirty = dirty().form;
}
""".replace("__ACTION__", action))
    assert page["posts"] == 1 and page["written"]
    assert page["initial"].startswith(T("settings_storage_saved")) and page["focus"]
    assert page["ok"] is (action == "stay")
    if action == "stay":
        assert page["replaced"]
    if action == "edit":
        assert not page["replaced"] and page["draft"] == 28 and page["dirty"] == "dirty"
    storage._cache = None
    assert next(r.limit for r in storage.current().locations if r.name == "Rack 1") == 25


@pytest.mark.parametrize("boundary,action", [
    ("state", "lock"), ("state", "jump"), ("state", "edit"),
    ("post", "lock"), ("post", "edit"),
])
def test_storage_save_interrupted_before_refresh(hub, stock, tmp_path, boundary, action):
    page = _drive_storage(hub, tmp_path, CHECK_STORAGE_SAVE + r"""
const boundary = "__BOUNDARY__", action = "__ACTION__";
const rowsNow = () => JSON.parse($("#set-storage").elements.locations.value);
const limit = () => rowsNow().find(r => r.name === "Rack 1").limit;
const ack = () => !!$('#set-storage > .group__foot .result[data-state="ok"]');
const f = await openAdd();
setField(f, "name", "Annex");
await submit(f);
await until(() => !form(), "new row");
await settled();
let release;
out.posts = out.reads = out.hashEvents = 0;
globalThis.api = async (url, body) => {
  if (url === path && body) out.posts++;
  const response = await read(url, body);
  if (url === path && body) out.assigned = annex(response.locations);
  if (!out.assigned) return response;
  if (url === path && !body) out.reads++;
  if (!release && (boundary === "post" ? url === path && body : url === "state" && !body)) {
    await new Promise(resolve => { release = resolve; });
    if (boundary === "state") response.delayedStorageState = true;
    out.released = true;
  }
  return response;
};
save();
await until(() => release, "committed write barrier");
const held = $("#set-storage");
out.before = ack();
if (action === "lock") {
  SW.setLock("locked");
  await unlock();
} else if (action === "jump") {
  globalThis.addEventListener("hashchange", () => out.hashEvents++);
  $('.subnav__link[data-id="general"]').click();
  out.desktop = location.hash === "#settings/general" && !SW.phone();
} else {
  await editLimit();
}
release();
await until(() => out.released, "barrier released");
await settled();
out.staleState = !!globalThis.S.delayedStorageState;
out.replaced = held !== $("#set-storage");
out.ack = ack();
out.current = annex(rowsNow());
out.dirty = dirty().form;
out.limit = limit();
out.reload = [...document.querySelectorAll("#set-storage button")].filter(shown).map(text);
if (boundary === "post" && action === "lock") {
  moveBtn("Rack 1", "up").click();
  $('#set-storage [data-action="undo-changes"]').click();
  out.undo = annex(rowsNow());
  await editLimit();
  // Observe the next proposed baseline without transmitting another write.
  globalThis.api = async (url, body) => {
    if (url === path && body) {
      out.base = annex(body.base_locations);
      out.sent = annex(body.locations);
      throw new Error("fixture captured draft");
    }
    return read(url, body);
  };
  save();
  await until(() => "base" in out, "proposed baseline");
}
out.disk = annex((await read(path)).locations);
""".replace("__BOUNDARY__", boundary).replace("__ACTION__", action))
    print(boundary, action, page)
    storage._cache = None
    persisted = {r.name: r for r in storage.current().locations}
    assert page["posts"] == 1 and page["assigned"] == page["disk"] == persisted["Annex"].id
    assert persisted["Rack 1"].limit == 20
    assert page["before"] is (boundary == "state")
    if action == "jump":
        assert page["desktop"] and page["hashEvents"] == 0
    if action == "edit":
        assert page["dirty"] == "dirty" and page["limit"] == 25
        if boundary == "post":
            assert T("restart_reload") in page["reload"]
    if boundary == "state":
        assert page["current"] == page["assigned"]
        assert not page["staleState"] and not page["replaced"]
    elif action == "lock":
        assert page["current"] == page["undo"] == page["base"] == page["sent"] == page["assigned"]
    assert not page["ack"]
