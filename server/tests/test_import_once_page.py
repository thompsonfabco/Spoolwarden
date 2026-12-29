"""F91 on the setup page, with the real import behind it: after a lost answer the same file adds nothing twice, also in a
browser that can keep nothing; only the button that says so adds the file a second time."""
import pytest
from fakes.local_inventory import Local, make_inventory
from spoolwarden import csv_io
from spoolwarden.inventory import mutations, save_records, save_replay
from spoolwarden.native_inventory_service import create_app
from starlette.testclient import TestClient
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_spools import _go, hub, stock  # noqa: F401  (fixtures)
from test_import_once import RULES


@pytest.fixture
def real(tmp_path, monkeypatch):
    """The Hub page's import goes to a real inventory service."""
    monkeypatch.setattr(save_replay, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(csv_io.storage, "current", lambda: RULES)
    save_records._kept.clear()
    make_inventory(tmp_path / "import.db")
    with TestClient(create_app(tmp_path / "import.db"), base_url="http://localhost") as service:
        client = Local(service)
        imports = csv_io.import_spools
        monkeypatch.setattr(csv_io, "import_spools", lambda sm, text, **kw: imports(client, text, **kw))
        yield client
    save_records._kept.clear()

# the page script that chooses the CSV file and unlocks the page first
PICK = r"""
const pick = async () => {
  if (!$("#csv-import-spools input[type=file]")) {
    $(".spools-more").click();
    (await until(() => $('[data-action="import-csv"]'), "spools csv menu")).click();
  }
  const input = await until(() => $("#csv-import-spools input[type=file]"), "spools import drawer");
  const data = new DataTransfer();
  data.items.add(new File(["vendor,name,material,net\nPolymaker,PolyLite PLA,PLA,1000\n"], "spools.csv", { type: "text/csv" }));
  input.files = data.files;
  input.dispatchEvent(new Event("change", { bubbles: true }));
  await until(() => $("#csv-import-spools tbody tr") && !$("#csv-import-spools [data-action=import-again]").disabled
      && (!$("#csv-import-spools .btn--primary").disabled || !$("#csv-import-spools [data-action=import-again]").hidden), "preview");
};
await unlock();
await until(() => $(".spools-more"), "spools more button");
"""


def test_a_lost_answer_adds_nothing_twice_and_the_named_button_adds_again(hub, stock, real, tmp_path):  # noqa: F811
    page = _go(hub, tmp_path, PICK + r"""
Storage.prototype.setItem = () => { throw new Error("the browser's storage is full"); };
await pick();
const fetched = window.fetch;
window.fetch = async (url, init) => {   // the Hub does the import, and its answer never arrives
  const reply = await fetched(url, init);
  if (!String(url).includes("dry_run=0")) return reply;
  window.fetch = fetched;
  await reply.clone().text();
  throw new TypeError("the connection broke");
};
const main = () => $("#csv-import-spools .btn--primary");
const named = () => $("#csv-import-spools [data-action=import-again]");
main().click();
await until(() => text($("#csv-import-spools")).includes("Choose the same file again to see what is there"), "lost");
await until(() => !named().hidden && !named().disabled, "the preview after the lost answer");
if (!text($("#csv-import-spools")).includes("This file was last imported on")) throw new Error("not told that it is there");
if (!main().disabled) throw new Error("the main button would add it again");
$("#csv-import-spools .detail__close").click();
await until(() => !$("#csv-import-spools"), "closed");
await pick();
if (!main().disabled || named().hidden) throw new Error("choosing the file again would add it again");
if (!text(named()).includes("Add all 1 again")) throw new Error("the button is not named: " + text(named()));
named().click();
await until(() => !$("#csv-import-spools"), "added a second time");
""")
    assert page is not None
    assert len(real.get("spool")) == 2
