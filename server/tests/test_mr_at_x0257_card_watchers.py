"""MR-AT-X0257: an Add spools card that is removed stops listening for changes of the places (and listens again when Undo brings it back) (RTA-X0257). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
No transport control."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

DRIVE_WATCHERS = """
location.hash = "#add";
const handBtn = await until(() => $$("button").find((b) => text(b) === T("add_new_filament")), "the New filament button");
const src = [...document.querySelectorAll("script[type=module]")].map((s) => s.src).find((u) => u.endsWith("/app.js"));
const core = await import(src.replace(/app\\.js$/, "app-core.js"));
const base = core.storageWatchers.length;
for (let i = 0; i < 3; i++) { handBtn.click(); await sleep(150); }
const added = core.storageWatchers.length - base;
for (let i = 0; i < 3; i++) {
  const gone = await until(() => $$(".add__card .btn").find((b) => text(b) === T("common_remove")), "a Remove button");
  gone.click(); await sleep(150);
}
const removed = core.storageWatchers.length - base;
const undo = $$(".toast button").find((b) => text(b) === T("common_undo"));
if (undo) undo.click();
await sleep(150);
return { added, removed, undone: core.storageWatchers.length - base, cards: $$(".add__card").length };
"""  # page script: three cards by hand, all removed, one put back; the number of places watchers after each step

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_removed_cards_stop_watching_the_places_and_undo_brings_one_back(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_WATCHERS)
    assert out["added"] == 3 and out["removed"] == 0 and out["undone"] == 1 and out["cards"] == 1, out

