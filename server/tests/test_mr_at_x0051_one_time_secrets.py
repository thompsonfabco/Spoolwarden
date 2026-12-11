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
window.__fake["POST /setup/api/enterprise/service-accounts"] = () => ({{ json: {{ token: "{TOKEN}", id: "sa1" }} }});
"""

# signed in as an Enterprise user until the page's own Sign out is pressed (the logout answer is a transport fake)
SIGNED_IN = """
window.__entUser = { id: "u1", username: "admin" };
const withUser = window.__patch["GET /setup/api/state"];
window.__patch["GET /setup/api/state"] = (j) => ({ ...withUser(j), enterprise_user: window.__entUser });
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
window.__fake["POST /setup/api/auth/logout"] = () => { window.__entUser = null; return { json: { ok: true } }; };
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
const expiryField = dlg.querySelector("input[name=sa_expires]").closest(".field");
const expiryLabel = expiryField.querySelector("label").textContent;
typeInto(dlg.querySelector("input[name=sa_expires]"), "__EXPIRY__");
btnIn(dlg, T("ent_sa_create_btn")).click();
const posted = await maybe(() => calls("enterprise/service-accounts").some((c) => c.key.startsWith("POST")), 50);
if (!posted) return {{ posted: false, expiry_label: expiryLabel, field_error: expiryField.dataset.state === "error" ? expiryField.textContent : "" }};
await sleep(3000);
const shown = () => $$("pre.code__text").filter((p) => document.contains(p) && p.textContent === "{TOKEN}").length;
const sent = JSON.parse(calls("enterprise/service-accounts").find((c) => c.key.startsWith("POST")).body);
const out = {{ posted: true, expiry_label: expiryLabel, sent_expires_days: "expires_days" in sent ? sent.expires_days : null, token_shown: shown() }};
if (__SIGN_OUT__) {{
  btnIn(document.body, T("ent_sign_out")).click();
  await until(() => calls("auth/logout").length, "the sign-out request");
  await until(() => S && !S.enterprise_user, "the state after sign-out");
  await sleep(1000);
  out.token_after_sign_out = shown();
  return out;
}}
const dismiss = btnIn($("main"), T("common_dismiss"));
if (dismiss) {{ dismiss.click(); await sleep(300); }}
out.token_after_dismiss = shown();
return out;
"""


def _drive(hub, tmp_path, name, expiry="", sign_out=False):
    script = DRIVE.replace("__EXPIRY__", expiry).replace("__SIGN_OUT__", "true" if sign_out else "false")
    return drive(hub, tmp_path, name, script, ARM + (SIGNED_IN if sign_out else ""))


def test_the_token_is_shown_in_the_live_page_until_dismissed(hub, tmp_path):
    out = _drive(hub, tmp_path, "x0051_token")
    assert out["token_shown"] == 1, "the one-time token was written to a node the refresh had already removed"
    assert out["token_after_dismiss"] == 0


def test_an_empty_expiry_is_left_out_and_the_field_names_the_hub_default(hub, tmp_path):
    out = _drive(hub, tmp_path, "x0051_expiry")
    assert out["sent_expires_days"] is None, "an emptied expiry was sent as a number"
    assert "90" in out["expiry_label"], out["expiry_label"]
    assert "never" not in out["expiry_label"].lower(), "the field still offers a never-expiring token the Hub cannot make"


def test_a_zero_expiry_is_refused_in_the_field_and_not_sent(hub, tmp_path):
    out = _drive(hub, tmp_path, "x0051_zero", expiry="0")
    assert out["posted"] is False, "a 0 expiry was sent; the Hub would have made a 90-day token"
    assert T("ent_sa_error_expires") in out["field_error"]


def test_the_held_token_is_dropped_on_sign_out(hub, tmp_path):
    out = _drive(hub, tmp_path, "x0051_signout", sign_out=True)
    assert out["token_shown"] == 1
    assert out["token_after_sign_out"] == 0, "the previous person's one-time token is still on the page after sign-out"
