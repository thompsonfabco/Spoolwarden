"""Filament removal must be confirmed before authorization or a catalog change."""
import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


# Supply a stable inventory and record authorization separately from deletion.
ARM = """
const catalog = "GET /setup/api/inventory/vendors";
const remove = "POST /setup/api/inventory/filaments/42/delete";
let deleted = false;
window.__fake[catalog] = () => ({json: {vendors: [], filaments: deleted ? [] : [
  {id: 42, vendor: "A & B", name: "PLA <b>Blue</b>"}
]}});
window.__fake[remove] = () => {
  if (window.refuse) return {status: 409, json: {error: "Filament in use"}};
  deleted = true;
  return {json: {ok: true}};
};
"""

# Use the page's destructive dialog and actual unlock controls.
OPEN = """
await pageUp();
if (!window.lockedTest) await unlockWithCode();
location.hash = "#settings/inventory";
const button = await until(() => $('[data-action="delete-filament-42"]'), "filament");
const posts = () => calls("POST /setup/api/inventory/filaments/");
const reads = () => calls("GET /setup/api/inventory/vendors").length;
const before = reads();
async function review() {
  button.focus();
  button.click();
  await until(() => posts().length || $("dialog[open]"), "confirmation or premature write");
  if (posts().length) throw new Error("Deletion sent before confirmation");
  const d = $("dialog[open]");
  if (!d || !d.textContent.includes(T("inventory_delete_filament_title")) ||
      !d.textContent.includes(T("inventory_delete_body")) ||
      !d.textContent.includes("A & B PLA <b>Blue</b>") ||
      document.activeElement !== btnIn(d, T("common_cancel"))) throw new Error("Unsafe confirmation");
  return d;
}
"""


def test_cancel_escape_and_confirm_filament_delete(hub, tmp_path):
    result = drive(hub, tmp_path, "confirm_filament", OPEN + """
for (const escape of [false, true]) {
  const d = await review();
  if (escape) d.requestClose(); else btnIn(d, T("common_cancel")).click();
  await until(() => !d.open && document.activeElement === button, "focus returned");
  if (posts().length || reads() !== before || !button.isConnected) throw new Error("Cancel changed inventory");
}
btnIn(await review(), T("inventory_delete")).click();
await until(() => !button.isConnected, "deleted filament");
return {reads: reads() - before, posts: posts().map(c => [c.url, JSON.parse(c.body).code === "__CODE__"])};
""", arm=ARM)
    assert result == {"reads": 1, "posts": [["/setup/api/inventory/filaments/42/delete", True]]}


@pytest.mark.parametrize("invalid", [False, True])
def test_locked_filament_delete_cancel(hub, tmp_path, invalid):
    result = drive(hub, tmp_path, "locked_filament", OPEN + """
btnIn(await review(), T("inventory_delete")).click();
const code = await until(() => $("dialog[open] input[name=code]"), "authorization");
const dlg = code.closest("dialog");
if (window.invalid) {
  typeInto(code, "12345678");
  $('[data-action=confirm]', dlg).click();
  await until(() => code.getAttribute("aria-invalid") === "true", "wrong code");
}
$('.dialog__foot [data-action=cancel]', dlg).click();
await until(() => !dlg.open, "unlock cancelled");
return [calls("POST /setup/api/code/check").length, posts().length, reads() - before, button.isConnected];
""", arm=ARM + """
window.lockedTest = true;
window.__fake["POST /setup/api/code/check"] = () => ({status:403, json:{error:"wrong_code", tries_left:2}});
""" + ("window.invalid = true;" if invalid else ""))
    assert result == [int(invalid), 0, 0, True]


def test_refused_filament_delete_keeps_row(hub, tmp_path):
    result = drive(hub, tmp_path, "refused_filament", OPEN + """
const d = await review();
btnIn(d, T("inventory_delete")).click();
await until(() => d.textContent.includes("Filament in use"), "in-use refusal");
return [posts().length, reads() - before, button.isConnected, d.open];
""", arm=ARM + "window.refuse = true;")
    assert result == [1, 0, True, True]
