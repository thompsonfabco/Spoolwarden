"""The Turn-off drawer of Print management on the real Hub page shows the drain step that is left before it offers Apply."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive
from spoolwarden import config
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.setup_page.app import SetupPage

COMMAND = "sudo spoolwarden print-management drain"  # what the owner runs on the Hub
STAGES = ("needed", "pending", "unknown", "clear")  # the drain at each opening of the drawer, in order

# transport controls: Enterprise and Print management on in the state answer; every POST of a module change is refused
ARM = r"""
window.__patch["GET /setup/api/state"] = window.__patch["POST /setup/api/state"] = (j) => {
  const mods = j.modules.filter((m) => m.name !== "print_management").map((m) => (m.name === "enterprise" ? { ...m, on: true } : m));
  mods.push({ name: "print_management", title: "Print management", description: "Example fleet", on: true, needs: ["enterprise"] });
  return { ...j, modules: mods };
};
window.__fake["POST /setup/api/modules"] = () => ({ status: 409, json: { error: "preview only" } });
"""

# the page script: opens and cancels the drawer once per stage
DRIVE = r"""
location.hash = "#features";
await pageUp();
const out = { drawers: [] };
for (let i = 0; i < 4; i++) {
  (await until(() => $('[data-key="print_management"][data-state="on"] button'), "the Turn off button")).click();
  const d = await until(() => { const x = $("dialog[open].dialog--drawer"); return x && ($(".features__after", x) || $(".banner", x)) && x; }, "the drawer read");
  out.drawers.push({ text: d.innerText, code: $$("code", d).map((c) => c.textContent),
    apply: !!$('[data-action="confirm"]:not([aria-disabled])', d) });
  $('[data-action="cancel"]', d).click();
  await until(() => !$("dialog[open]"), "the drawer closed");
}
out.writes = window.__calls.filter((c) => /^POST .*api\/(modules|production|apply)/.test(c.key)).map((c) => c.key);
return out;
"""


@pytest.fixture
def stages(monkeypatch):
    """Each preview of Print management meets the next drain stage: the settings and the database verdict are supplied."""
    seen = []
    preview, load = SetupPage.preview, config.load

    def verdict(stage):
        if stage == "unknown":
            raise StoreUnavailable("offline")
        return stage == "clear"

    async def staged(self, request, body):
        if request.query_params.get("name") != "print_management":
            return await preview(self, request, body)
        stage = STAGES[len(seen)]
        seen.append(stage)
        cfg = load()
        cfg = {**cfg, "modules": {**cfg["modules"], "enterprise": True, "print_management": True},
               "print_management": {"profile": "manual_core", "draining": stage != "needed"}}
        reader = SimpleNamespace(read=SimpleNamespace(production_drain_clear=lambda: verdict(stage)))
        with monkeypatch.context() as supplied:
            supplied.setattr(config, "load", lambda *a, **kw: cfg)
            supplied.setattr(store, "get", lambda *a, **kw: reader)
            return await preview(self, request, body)

    monkeypatch.setattr(SetupPage, "preview", staged)
    return seen


def test_the_drawer_names_the_drain_step(stages, hub, tmp_path):  # noqa: F811  (the page binds its routes after `stages`)
    out = drive(hub, tmp_path, "drainpreview", DRIVE, ARM)
    assert stages == list(STAGES) and out["writes"] == []
    needed, pending, unknown, clear = out["drawers"]
    for drawer, key in ((needed, "features_drain_needed"), (pending, "features_drain_pending")):
        words = T(key).replace("{feature}", "Print management").split("`")[0]
        assert words in drawer["text"] and drawer["code"] == [COMMAND] and not drawer["apply"]
    assert T("features_drain_unknown").replace("{feature}", "Print management") in unknown["text"] and unknown["apply"]
    assert "drain" not in clear["text"].lower() and clear["apply"]
