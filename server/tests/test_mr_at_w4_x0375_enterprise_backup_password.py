"""MR-AT-W4-X0375: turning Enterprise on while no backup password is set asks for one on the spot, with the Backups page's
password form, and sends it to POST /setup/api/backups/password (RTA-X0375). With a password already set, nothing is asked. Real
Hub page. Transport controls: the Hub's answers to the preview and the switch (the test Hub must not turn Enterprise on), the
backup list (the password state) and the password route (the request it gets is what the test reads)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

# transport controls: preview and switch answered by the test; the password state comes from the backup list (`%SET%` true or false)
ARM = """
const reply = (json) => () => ({ status: 200, json });
window.__fake["GET /setup/api/modules/preview"] = reply({ name: "enterprise", on: true, notes: [], needs: [], after: ["server", "enterprise"], refused: null });
window.__fake["POST /setup/api/modules"] = reply({ changed: true, modules: ["server", "enterprise"],
  notes: ["Enterprise is on, so backups stop until a backup password is set: use the Backups page, or sudo spoolwarden backup password."] });
window.__fake["POST /setup/api/backups/list"] = reply({ backups: [], keep_days: 30, password_set: %SET% });
window.__fake["POST /setup/api/backups/password"] = reply({ set: true });
"""

# the page script: presses Turn on of Enterprise, applies, and reads back the prompt that follows (and answers it when asked to)
DRIVE = """
location.hash = "#features";
await pageUp();
await unlockWithCode();
const row = await until(() => $('.coll--features [data-key="enterprise"]'), "the Enterprise row");
row.querySelector("button").click();
const drawer = await until(() => $("dialog[open].dialog--drawer"), "the drawer");
const apply = await until(() => { const b = btnIn(drawer, T("features_drawer_apply")); return b && b.getAttribute("aria-disabled") !== "true" ? b : null; }, "Apply");
apply.click();
await until(() => !$("dialog[open].dialog--drawer"), "the drawer to close");
const ask = await maybe(() => $$("dialog[open]").find((d) => d.querySelector("input[name=backup_password]")), %TICKS%);
const out = { asked: !!ask };
if (ask && %ANSWER%) {
  typeInto($("input[name=backup_password]", ask), "correct horse 1");
  typeInto($("input[name=backup_password_again]", ask), "correct horse 1");
  $('[data-action="confirm"]', ask).click();
  await until(() => !$$("dialog[open]").some((d) => d.querySelector("input[name=backup_password]")), "the prompt to close");
  out.sent = calls("backups/password").map((c) => JSON.parse(c.body).password);
  out.shown = document.body.innerText.includes("correct horse 1");
}
return out;
"""


def _run(hub, tmp_path, name, password_set, answer):
    arm = ARM.replace("%SET%", "true" if password_set else "false")
    script = DRIVE.replace("%TICKS%", "30" if password_set else "100").replace("%ANSWER%", "true" if answer else "false")
    return drive(hub, tmp_path, name, script, arm)


def test_turning_enterprise_on_without_a_backup_password_asks_for_one(hub, tmp_path):
    out = _run(hub, tmp_path, "w4x0375", False, True)
    assert out["asked"], "no backup password prompt after Enterprise was turned on"
    assert out["sent"] == ["correct horse 1"], "the password did not go to backups/password: " + str(out)
    assert not out["shown"], "the password was shown on the page"


def test_turning_enterprise_on_with_a_backup_password_asks_nothing(hub, tmp_path):
    out = _run(hub, tmp_path, "w4x0375set", True, False)
    assert not out["asked"], "a backup password was asked for though one is set"
