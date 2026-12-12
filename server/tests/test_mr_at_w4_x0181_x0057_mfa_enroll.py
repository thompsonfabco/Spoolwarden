"""MR-AT-W4 X0181 / X0057: an account that already has MFA is asked for its current code when it enrolls again, and the
recovery codes the enrol step returned stay on the page after the confirm step (RTA-X0181, RTA-X0057). Real Hub page.
Transport controls: the state answer says Enterprise is on and who is signed in; the Enterprise routes (whose real answers
need PostgreSQL) answer as the real ones do: enrol returns the recovery codes, confirm returns none."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: Enterprise on, a signed-in local account with MFA, an overview read, and the enrol and confirm answers
ARM = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, enterprise_user: { username: "ann", display_name: "Ann", source: "local", mfa_enabled: true },'
       ' modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });\n'
       'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n'
       'window.__fake["GET /setup/api/enterprise/overview"] = () => ({ json: { toggles: {}, policy: {}, rbac: {} } });\n'
       'window.__fake["POST /setup/api/auth/mfa/enroll"] = () => ({ json: { ok: true, secret: "JBSWY3DPEHPK3PXP", recovery_codes: ["aaaa-1111", "bbbb-2222"] } });\n'
       'window.__fake["POST /setup/api/auth/mfa/confirm"] = () => ({ json: { ok: true } });\n')

# the page script: presses Enroll, answers the code dialog when there is one, then confirms and reads back what stays shown
DRIVE = """
location.hash = "#enterprise/overview";
await pageUp();
await unlockWithCode();
const enroll = await until(() => $$("button").find((b) => b.textContent.trim() === T("ent_mfa_enroll_btn")), "the Enroll button");
enroll.click();
const dlg = await maybe(() => { const d = $("dialog[open]"); return d && d.querySelector("input") ? d : null; }, 30);
if (dlg) {
  typeInto(dlg.querySelector("input"), "123456");
  btnIn(dlg, T("ent_mfa_enroll_btn")).click();
}
await until(() => calls("auth/mfa/enroll").length, "the enrol request");
const enrolBody = JSON.parse(calls("auth/mfa/enroll")[0].body || "{}");
const codeBox = await until(() => $("input[name=mfa_code]"), "the confirm code box");
const sec = codeBox.closest("section");
typeInto(codeBox, "654321");
btnIn(sec, T("ent_mfa_confirm_btn")).click();
await until(() => calls("auth/mfa/confirm").length, "the confirm request");
await sleep(800);
return { asked: !!dlg, enrol_body: enrolBody, shown: sec.textContent };
"""


def test_an_account_with_mfa_sends_its_current_code_to_enroll(hub, tmp_path):
    out = drive(hub, tmp_path, "w4_x0181", DRIVE, ARM)
    assert out["asked"], "the page did not ask for the current code"
    assert out["enrol_body"].get("current_code") == "123456", f"the enrol request has no current_code: {out['enrol_body']}"


def test_the_recovery_codes_stay_shown_after_the_confirm_step(hub, tmp_path):
    out = drive(hub, tmp_path, "w4_x0057", DRIVE, ARM)
    assert "aaaa-1111" in out["shown"] and "bbbb-2222" in out["shown"], "the recovery codes were lost at the confirm step"
