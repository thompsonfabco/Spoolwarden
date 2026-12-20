"""RTA-X0201. A confirmed delete of a vendor or filament takes its row and its Delete button away at once, and no later
answer brings them back."""
import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.parametrize("kind", ["vendor", "filament"])      # both lists of the screen

# Three vendors and filaments; a delete removes one, and window.failRead can refuse a later list.
ARM = """
const gone = new Set();
window.__fake["GET /setup/api/inventory/vendors"] = () => {
  if (window.failRead && window.failRead(gone.size)) return { status: 500, json: { error: "Catalogue refresh failed" } };
  const left = (k) => [41, 42, 43].filter((id) => !gone.has(k + id));
  return { json: { vendors: left("vendor").map((id) => ({ id, name: "Maker " + id, filaments: 0 })),
    filaments: left("filament").map((id) => ({ id, name: "PLA " + id, vendor: "Other" })) } };
};
for (const kind of ["vendor", "filament"]) for (const id of [41, 42, 43])
  window.__fake["POST /setup/api/inventory/" + kind + "s/" + id + "/delete"] = () => { gone.add(kind + id); return { json: { ok: true } }; };
"""

# Opens the list unlocked, with a reader of the rows left and a delete as a person does it.
OPEN = """
await pageUp();
await unlockWithCode();
location.hash = "#settings/inventory";
const READ = "GET /setup/api/inventory/vendors";
const find = (id) => $('[data-action="delete-KIND-' + id + '"]');
const left = () => [41, 42, 43].filter((id) => find(id) || $('[data-KIND="' + id + '"]'));
async function remove(id) {
  (await until(() => find(id), "the Delete button")).click();
  if ("KIND" === "filament") btnIn(await until(() => $("dialog[open]"), "the question"), T("inventory_delete")).click();
}
await until(() => find(42), "the list");
"""


def test_a_deleted_row_goes_even_when_the_list_cannot_be_read(hub, tmp_path, kind):  # noqa: F811
    got = drive(hub, tmp_path, "unread_" + kind, (OPEN + """
const draft = $('[name="vendor_name_43"]');
typeInto(draft, "Draft");
await remove(42);
const said = await until(() => $$("#inv-vendors .result__text").map((x) => x.textContent).find((x) => x.includes("Catalogue refresh failed")), "the failed read");
return { left: left(), said, draft: draft.isConnected && draft.value };
""").replace("KIND", kind), arm=ARM + "window.failRead = (n) => n > 0;")
    assert got == {"left": [41, 43], "said": T("inv_vendors_deleted") + " Catalogue refresh failed.", "draft": "Draft"}


def test_an_older_list_does_not_bring_a_deleted_row_back(hub, tmp_path, kind):  # noqa: F811
    got = drive(hub, tmp_path, "late_" + kind, (OPEN + """
const held = window.__hold[READ] = [];
await remove(41);
await until(() => held.length === 1, "the held list");
delete window.__hold[READ];
await remove(42);
const reads = calls(READ).length;
await until(() => left().join() === "43" && calls(READ).length >= reads, "the newer list");
await sleep(300);
held[0](); await sleep(400);
return left();
""").replace("KIND", kind), arm=ARM)
    assert got == [43]
