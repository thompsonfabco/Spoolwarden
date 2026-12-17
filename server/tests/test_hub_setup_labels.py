"""RTA-X0348. Read the Hub's feature requirements and inventory field labels in Chromium."""
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


def test_local_reader_requirement_uses_plain_language(hub, tmp_path):
    """Use the real module registry so changes to its free-text requirement reach the page."""
    page = drive(hub, tmp_path, "reader_requirement", """
await pageUp();
location.hash = "#features";
const row = await until(() => $('.coll--features [data-key="local_intake"]'), "the local reader row");
return { needs: $('[data-col="needs"]', row).textContent, summary: $(".coll__sub", row).textContent };
""")
    assert "reader" in page["needs"].lower(), page
    assert "local_intake.url" not in page["needs"], page
    assert "local_intake.url" not in page["summary"], page


def test_inventory_field_labels_use_readable_names(hub, tmp_path):
    """Seed a built-in field, a custom field with a default name and one with an owner's name."""
    page = drive(hub, tmp_path, "inventory_field_labels", """
await pageUp();
await unlockWithCode();
location.hash = "#settings/inventory";
const items = () => $$('#inv-fields [data-entity="spool"] li');
await until(() => items().length === 4, "four spool field definitions");
const rows = items().map(item => item.innerText.trim());
const input = part => $('[name="spool_' + part + '"]');
function edit(index) {
  btnIn(items()[index], T("common_edit")).click();
  return ["key", "name", "type", "order"].map(part => input(part).value);
}
const imported = edit(3), named = edit(2), custom = edit(1), original = edit(0);
if (original[0] !== "box_humidity") throw new Error("Edit lost the original spool field key");
typeInto(input("name"), "Dry cabinet RH");
$('[data-action="save-field-spool"]').click();
await until(() => items()[0]?.innerText.includes("Dry cabinet RH"), "the saved humidity name");
const posts = calls("POST /setup/api/inventory/fields/spool/").map(call => {
  const {name, field_type, order} = JSON.parse(call.body);
  return {url: call.url, name, field_type, order};
});
return { rows, imported, named, custom, original, posts, saved: items()[0].innerText.trim(), reopened: edit(0) };
""", arm="""
const fields = [
  { key: "box_humidity", name: "box_humidity", field_type: "float", order: 0 },
  { key: "dry_box_number", name: "dry_box_number", field_type: "integer", order: 1 },
  { key: "rack_code", name: "Bay ID", field_type: "text", order: 2 },
  { key: "__", name: "__", field_type: "text", order: 3 },
];
window.__fake["GET /setup/api/inventory/fields/spool"] = () => ({ json: { fields } });
window.__fake["POST /setup/api/inventory/fields/spool/box_humidity"] = call => {
  const {name, field_type, order} = JSON.parse(call.body);
  fields[0] = { ...fields[0], name, field_type, order };
  return { json: { fields } };
};
""")
    humidity, custom, named, imported = page["rows"]
    assert imported.startswith("__"), page
    assert page["imported"] == ["__", "__", "text", "3"], page
    assert humidity.startswith("Box humidity") and "Decimal number" in humidity, page
    assert custom.lower().startswith("dry box number"), page
    assert named.startswith("Bay ID"), page
    assert page["named"] == ["rack_code", "Bay ID", "text", "2"], page
    assert page["custom"] == ["dry_box_number", "dry_box_number", "integer", "1"], page
    assert page["original"] == ["box_humidity", "box_humidity", "float", "0"], page
    assert page["posts"] == [{"url": "/setup/api/inventory/fields/spool/box_humidity",
                              "name": "Dry cabinet RH", "field_type": "float", "order": 0}], page
    assert page["saved"].startswith("Dry cabinet RH"), page
    assert page["reopened"] == ["box_humidity", "Dry cabinet RH", "float", "0"], page
