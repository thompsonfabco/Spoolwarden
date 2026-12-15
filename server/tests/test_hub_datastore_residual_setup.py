"""Storage counts can fail independently of the saved list and its editor."""

from spoolwarden import datastore_mode as dm, storage_api
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from test_hub_storage_locations import START, _drive_storage, stock  # noqa: F401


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
out.notice = text($('#set-storage .banner--bad[data-notice="datastore_refused"]'));
out.full = cells("Rack 1").full;
out.first = names()[0];
""")
    assert saved and reload_attempted
    assert page["before"] == "18 of 20 spools" and page["full"] == T("status_failed")
    assert page["first"] == "Rack 1"
    assert refusal.reason in page["notice"] and refusal.action in page["notice"]
