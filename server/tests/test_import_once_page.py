"""F91 on the setup page: an import whose answer was lost keeps its id in the browser, also over a reload, so the same file
finishes it; an answered one is forgotten, so choosing the file again is a new import. The Hub's answers are stand-ins."""
from spoolwarden.setup_console import history_tab
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_spools import _go, hub, stock  # noqa: F401  (fixtures)

PICK = r"""  // chooses the CSV file in the import drawer, opening it when it is shut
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
  await until(() => $("#csv-import-spools tbody tr") && !$("#csv-import-spools .btn--primary").disabled, "preview");
};
await unlock();
await until(() => $(".spools-more"), "spools more button");
"""


def test_a_lost_answer_keeps_the_id_and_an_answer_forgets_it(hub, stock, tmp_path, monkeypatch):  # noqa: F811
    seen = []

    def answer(page, kind, raw_text, dry_run, actor, import_id=None):
        seen.append((dry_run, import_id))
        return {"rows": [{"n": 1, "ok": True, "problems": [], "line": "one"}], "add": 1, "before": 0, "total": 1}
    monkeypatch.setattr(history_tab, "_call_import", answer)
    page = _go(hub, tmp_path, PICK + r"""
await pick();
const real = window.fetch;
window.fetch = async (url, init) => {   // the Hub does the import, and its answer never arrives
  const reply = await real(url, init);
  if (!String(url).includes("dry_run=0")) return reply;
  window.fetch = real;
  throw new TypeError("the connection broke");
};
$("#csv-import-spools .btn--primary").click();
await until(() => text($("#csv-import-spools")).includes("no spool is added twice"), "the sentence of the lost answer");
$("#csv-import-spools .detail__close").click();
await until(() => !$("#csv-import-spools"), "closed");
await pick();
$("#csv-import-spools .btn--primary").click();
await until(() => !$("#csv-import-spools"), "imported");
await pick();
""")
    assert page is not None
    ids = [i for _, i in seen]
    assert [d for d, _ in seen] == [True, False, True, True, False, True]
    assert len(set(ids[:5])) == 1 and ids[0] and ids[5] != ids[0]
