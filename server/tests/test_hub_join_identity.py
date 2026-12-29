"""Mounted counterparts of the core identity checks."""
import pytest
from spoolwarden import storage, storage_api as api
from test_join_identity import partial
from test_hub_storage_locations import hub_app, hub, stock, _drive_storage  # noqa: F401


@pytest.mark.browser_audit
@pytest.mark.parametrize("state", ["matching","missing","rotated","registration","registration-changed"])
def test_mounted(hub, stock, tmp_path, monkeypatch, state):
    sm, unchanged = partial(tmp_path, monkeypatch, state)
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.configured_client", lambda *a,**kw: sm)
    page = _drive_storage(hub,tmp_path,r"""
await unlock();
const send = globalThis.api;
out.posts=0;
globalThis.api = async (url, body, ...args) => {
  if (url==="settings/storage" && body) out.posts++;
  try {
    const response = await send(url,body,...args);
    if (url==="settings/storage/preview") out.preview=response.ok;
    return response;
  } catch(e) {
    if (url==="settings/storage/preview") out.status=e.status;
    throw e;
  }
};
out.before=cells("Annex").full;
out.known=SW.t("storage_used_limit",{used:2,limit:2});
out.unknown=SW.t("status_failed");
const f=await openEdit("Rack 2");
setField(f,"limit","18");
await submit(f);
await until(()=>!form() && (out.status || out.preview!==undefined),"preview response");
await settled();
out.after=cells("Annex").full;
out.limit=JSON.parse($("#set-storage").elements.locations.value).find(x=>x.name==="Rack 2").limit;
out.dirty=dirty().form;
out.message=$("#set-storage").innerText;
""")
    print(state,page)
    assert page["posts"] == 0 and page["dirty"] == "dirty" and int(page["limit"]) == 18
    assert page["before"] == page["after"]
    if state in ("matching","registration"):
        assert page["preview"] and page["before"] == page["known"]
    else:
        assert page["status"] == 409 and page["before"] == page["unknown"]
        assert api.say("storage_fix_review_inventory") in page["message"]
    unchanged()


@pytest.mark.browser_audit
@pytest.mark.parametrize("result", ["changed", "older", "unknown", "other_status"])
def test_preview_reason_is_independent_of_display(hub, stock, tmp_path, monkeypatch, result):
    sm, unchanged = partial(tmp_path, monkeypatch, "missing")
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.configured_client", lambda *a, **kw: sm)
    # The second operation can discover a different failure. Never reuse the first reason.
    def refused(client, body):
        if result == "changed":
            with monkeypatch.context() as patch:
                def mismatch(*args):
                    raise storage.InventoryMismatch()
                patch.setattr(api, "peek_bound_spools", mismatch)
                return preview(client, body)
        reason = {"older": None, "unknown": "future", "other_status": "mismatch"}[result]
        raise api.StorageRefused("Separate refusal.", [], 400 if result == "other_status" else 409,
                                 inventory_reason=reason)

    preview = api.preview
    monkeypatch.setattr(api, "preview", refused)
    page = _drive_storage(hub, tmp_path, r"""
await unlock();
out.title = $('[data-col="full"] .storage__text', rowOf("Annex")).title;
const send = globalThis.api;
globalThis.api = async (...args) => {
  try { return await send(...args); }
  catch (e) {
    if (args[0] === "settings/storage/preview") out.response = e.data;
    throw e;
  }
};
const f = await openEdit("Rack 2");
setField(f, "limit", "18");
await submit(f);
out.warning = text(await until(() => $('[data-notice="preview_failed"]'), "preview warning"));
out.dirty = dirty().form;
""")
    unchanged()
    assert page["dirty"] == "dirty"
    assert page["title"] == api.say("storage_error_inventory_identity")
    assert page["response"]["errors"] == []
    if result == "changed":
        assert page["response"]["inventory_reason"] == "mismatch"
        assert api.say("storage_error_inventory_mismatch") in page["warning"]
        assert api.say("storage_fix_review_inventory") in page["warning"]
    else:
        assert "Separate refusal." in page["warning"]
        if result == "older":
            assert "inventory_reason" not in page["response"]
    assert page["title"] not in page["warning"]
