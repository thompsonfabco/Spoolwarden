"""The Storage page shows the reason an edit cannot be saved as soon as the Hub's preview gives it, before Save."""
import pytest

from spoolwarden import storage, storage_api as api
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from test_hub_storage_locations import CHECK_STORAGE_SAVE, _drive_storage
from test_s1_data_locations_csv import FakeSm

DRIVE = CHECK_STORAGE_SAVE + r"""
out.previews = []; out.posts = 0;
globalThis.api = async (url, body, ...rest) => {
  if (url === path && body) out.posts++;
  const r = await read(url, body, ...rest);
  if (url === path + "/preview") out.previews.push({ok: r.ok, errors: r.errors});
  return r;
};
const f = await openEdit("Box");
setField(f, "count", "2");
await submit(f);
await until(() => !form() && out.previews.length, "preview");
await settled();
out.row = text($(".storage__errors", rowOf("Box")));
out.seen = $("#set-storage").innerText.includes("Box 03");
"""      # edits one row, waits for the preview, never presses Save


@pytest.mark.browser_audit
def test_preview_reason_is_on_the_row_before_save(hub_app, hub, tmp_path, monkeypatch):  # noqa: F811
    storage.save(storage.Storage([storage.Location("Peer", limit=9),
                                  storage.Location("Box", storage.CONTAINERS, count=3, fill=storage.ANY),
                                  storage.Location("Sealed", sealed=True),
                                  storage.Location("Overflow", overflow=True, default_overflow=True)]))
    sm = FakeSm(["Box 01"])
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.Spoolman", lambda *a, **k: sm)
    real = api.preview

    def preview(client, body):
        if len(sm.spools) == 1:             # another person puts a spool in Box 03 after the page was opened
            sm.spools.append({"id": 2, "location": "Box 03"})
        return real(client, body)

    monkeypatch.setattr(api, "preview", preview)
    page = _drive_storage(hub, tmp_path, DRIVE)
    print("PREVIEW", page)
    first = page["previews"][0]
    assert not first["ok"] and "Box 03" in first["errors"][0]["error"] and not page["posts"]    # the Hub did say why
    assert page["seen"] and "Box 03" in (page["row"] or ""), "the page does not show the reason"
