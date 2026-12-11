"""MR-AT-X0223: the User filter of the Enterprise activity page lists names, never "[object Object]" (RTA-X0223). Real Hub
page. Transport controls: the state answer says Enterprise is on, and the activity route (whose real answer needs
PostgreSQL) answers with events whose actor is the Hub's {type, id, name} object with no id, as the event sink writes it
for an actor without an account."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: Enterprise on, and activity events of an actor that has a name and no id
ARM = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });\n'
       'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n'
       'window.__fake["GET /setup/api/enterprise/activity"] = () => ({ json: { events: [\n'
       '  { at: 1700000000, kind: "settings.changed", title: "Changed", actor: { type: "system", id: "", name: "scheduler" } },\n'
       '  { at: 1700000100, kind: "auth.login", title: "Signed in", actor: { type: "user", id: "ada", name: "Ada" } }] } });\n'
       'window.__fake["GET /setup/api/enterprise/siem"] = () => ({ json: { enabled: false, siem: {} } });\n')

# the page script: the options of the User filter
DRIVE = """
location.hash = "#enterprise/activity";
await pageUp();
const sel = await until(() => $('select[name="filter_user"]'), "the User filter");
return { options: $$("option", sel).map((o) => o.textContent.trim()) };
"""


def test_the_user_filter_lists_names(hub, tmp_path):
    out = drive(hub, tmp_path, "x0223", DRIVE, ARM)
    assert not [o for o in out["options"] if "object" in o], f"the filter lists an object: {out['options']}"
    assert "scheduler" in out["options"] and "ada" in out["options"]
