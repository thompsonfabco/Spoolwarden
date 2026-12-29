"""Mounted reader offers during ordinary Devices refreshes."""

import pytest
from starlette.responses import JSONResponse

from spoolwarden import reader_tokens

from test_hub_device_tab import DEVICES_PRELUDE, _drive
from test_hub_page_audit import HttpsOrigin, hub_app, hub_change  # noqa: F401
from test_setup_page import env, helper, manager  # noqa: F401


# Hold a completed list response so the next refresh can overtake it.
OFFER_SCRIPT = DEVICES_PRELUDE + """
unlock();
const row = () => $$(".coll--paired .coll__item").find(i => text($(".devices__name", i)) === "Tag Reader for Workshop X1");
const form = () => dlg() && $("form.group", dlg());
const openReader = async () => {
  $('[data-action="open"]', row()).click();
  await until(() => form()?.elements.scan_cooldown_ms, "reader settings");
};
const sample = () => {
  const update = $('[data-action="device-ota"]', dlg());
  return [row().innerText.includes("Out of date"), dlg().innerText.includes("Out of date"),
    !!update?.getClientRects().length && !update.matches(':disabled,[aria-disabled=true]')];
};
await until(() => row() && !$('[aria-busy=true]:not(button)'), "initial reader list");
await openReader();
out.initial = sample();
const first = dlg(), field = form().elements.scan_cooldown_ms;
field.focus();
field.value = "3210";
field.dispatchEvent(new Event("input", { bubbles: true }));
field.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => form().dataset.state === "dirty", "dirty reader settings");

const get = window.fetch;
let release, returned = false;
window.fetch = async (u, o) => {
  const r = await get(u, o);
  if (!release && r.url.endsWith("/devices")) {
    await new Promise(resolve => { release = resolve; });
    returned = true;
  }
  return r;
};
const old = window.refresh();
await until(() => release, "older device list");
out.offer = await (await fetch("/_change_offer")).json();
await window.refresh();
await until(() => row() && !$('[aria-busy=true]:not(button)'), "newer device list");
out.fresh = sample();
release();
await old;
await until(() => returned, "release older list");
await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
out.late = sample();
out.kept = dlg() === first && field === document.activeElement && field === form().elements.scan_cooldown_ms
  && field.value === "3210" && form().dataset.state === "dirty";
$('[data-action="undo-changes"]', form()).click();
$('.dialog__foot [data-action="confirm"]', dlg()).click();
await until(closed, "reader closed");
await openReader();
out.reopened = sample();
out.writes = sent.filter(([path]) => path.startsWith("device/"));
return out;
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("available", [False, True], ids=["withdraw", "restore"])
def test_reader_offer_refresh(hub_change, tmp_path, monkeypatch, available):
    tid, = [r["id"] for r in reader_tokens.readers() if r["name"] == "Tag Reader for Workshop X1"]
    reader_tokens.record_seen([dict(id=tid, build=100, seen_at="2026-12-01T00:00:00+00:00")], now=1800000000)
    offer = None if available else 200
    monkeypatch.setattr(reader_tokens, "offered_build", lambda: offer)
    original = HttpsOrigin.__call__

    async def change_offer(self, scope, receive, send):
        nonlocal offer
        if scope.get("path") == "/_change_offer":
            offer = 200 if available else None
            return await JSONResponse(offer)(scope, receive, send)
        return await original(self, scope, receive, send)

    monkeypatch.setattr(HttpsOrigin, "__call__", change_offer)
    page = _drive(hub_change + "#devices", tmp_path, OFFER_SCRIPT, 1280, "light")
    assert page["initial"] == [not available] * 3, page
    assert page["offer"] == offer and not page["writes"], page
    assert page["reopened"] == [available] * 3, page
    assert page["fresh"] == page["late"] == page["reopened"], page
    assert page["kept"], page
