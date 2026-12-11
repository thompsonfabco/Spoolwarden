"""MR-AT-X0051: a one-time secret (service account token) is shown in the live page after the save's refresh, stays until the
person dismisses it, and an emptied expiry is not sent as 0 (RTA-X0051). Real Hub page and its controls (Enterprise, Users,
Create Service Account). The real Enterprise routes need PostgreSQL, so the transport controls put the answers of the
Enterprise routes in place (users, roles, service accounts; the create answer carries a token and the request is kept) and
the state answer says Enterprise is on."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

TOKEN = "swsa_ONE_TIME_TOKEN_0123456789"      # the token the create answer carries

# transport controls set before the page's own scripts (what the test Hub cannot do by itself)
ARM = f"""
window.__patch["GET /setup/api/state"] = (j) => ({{ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), {{ name: "enterprise", on: true }}] }});
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
const fakeRead = (json) => () => ({{ json }});
window.__fake["GET /setup/api/enterprise/users"] = fakeRead({{ users: [{{ id: "u1", username: "admin", role: "administrator", active: true, source: "local" }}] }});
window.__fake["GET /setup/api/enterprise/roles"] = fakeRead({{ roles: [], builtin_roles: {{ administrator: {{ name: "administrator" }}, viewer: {{ name: "viewer" }} }}, sections: {{}} }});
window.__fake["GET /setup/api/enterprise/service-accounts"] = fakeRead({{ service_accounts: [] }});
window.__fake["POST /setup/api/enterprise/service-accounts"] = (c) => (JSON.parse(c.body).expires_days === 0 ? {{ status: 400, json: {{ error: "expires_in_days must be at least 1", field: "expires_in_days" }} }}
  : {{ json: {{ token: "{TOKEN}", id: "sa1" }} }});
"""

# the page script: presses the page's controls and reads back what the page shows
DRIVE = f"""
location.hash = "#enterprise/users";
await pageUp();
await unlockWithCode();
await until(() => typeof S !== "undefined" && S.modules.some((m) => m.name === "enterprise" && m.on), "the state with Enterprise on");
const add = await until(() => btnIn($("main"), T("ent_sa_add")), "the Create Service Account button");
add.click();
const dlg = await until(() => {{ const d = $("dialog[open]"); return d && d.querySelector("input[name=sa_name]") ? d : null; }}, "the create dialog");
typeInto(dlg.querySelector("input[name=sa_name]"), "ci-bot");
typeInto(dlg.querySelector("input[name=sa_expires]"), "");
btnIn(dlg, T("ent_sa_create_btn")).click();
await until(() => calls("enterprise/service-accounts").some((c) => c.key.startsWith("POST")), "the create request");
await sleep(3000);
const shown = () => $$("pre.code__text").filter((p) => document.contains(p) && p.textContent === "{TOKEN}").length;
const sent = JSON.parse(calls("enterprise/service-accounts").find((c) => c.key.startsWith("POST")).body);
const out = {{ sent_expires_days: "expires_days" in sent ? sent.expires_days : null, token_shown: shown() }};
const dismiss = btnIn($("main"), T("common_dismiss"));
if (dismiss) {{ dismiss.click(); await sleep(300); }}
out.token_after_dismiss = shown();
return out;
"""


def test_the_token_is_shown_in_the_live_page_until_dismissed(hub, tmp_path):
    out = drive(hub, tmp_path, "x0051_token", DRIVE, ARM)
    assert out["token_shown"] == 1, "the one-time token was written to a node the refresh had already removed"
    assert out["token_after_dismiss"] == 0


def test_an_emptied_expiry_is_not_sent_as_zero(hub, tmp_path):
    out = drive(hub, tmp_path, "x0051_expiry", DRIVE, ARM)
    assert out["sent_expires_days"] is None, "an emptied expiry was sent as a number the Hub refuses"
