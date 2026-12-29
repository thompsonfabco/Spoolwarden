"""The storage editor shows a failed rename's recovery instructions without its raw error."""
from spoolwarden import datastore_mode as dm, storage_api
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from test_hub_storage_locations import _drive_storage, stock  # noqa: F401


def test_failed_rename_displays_datastore_action(hub, stock, tmp_path, monkeypatch):
    refusal = dm.DatastoreRefused("sealed_source")
    job = {"state": "failed", "error": "/private/diagnostic", **dm.refusal_fields(refusal)}

    def save(sm, body):
        job["id"] = body["job_id"]
        return {"ok": True, "saved": False, "job": {"id": job["id"], "steps": 21}}

    monkeypatch.setattr(storage_api, "save", save)
    monkeypatch.setattr(storage_api, "job_state", lambda: job)
    page = _drive_storage(hub, tmp_path, r"""
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(800);
moveBtn("Rack 1", "up").click();
await settled();
$("#set-storage [type=submit]").click();
out.result = await until(() => text($('#set-storage .group__foot .result[data-state="bad"] .result__text')), "failed rename");
""")
    assert refusal.reason in page["result"] and refusal.action in page["result"]
    assert dm.REASONS[refusal.reason] in page["result"]
    assert "/private/" not in page["result"]
