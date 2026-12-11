"""MR-AT-X0391: a row of Logs > Activity links to the spool or printer it is about, from the event's subject, when the Hub gives the
event no action of its own (the Hub gives actions to alerts only); an event that removed its thing has no link (RTA-X0391). Real
Hub page. Transport control: the activity answer (the test Hub has no event history)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM = """
const row = (id, kind, subject) => ({ id, at: "2026-11-02T10:15:00Z", kind, severity: "info", subject, actor: { type: "page", id: "", name: "Hub page" },
  data: {}, title: kind, text: "Text of " + kind, action: null, undone: false, undo: { possible: false, why_not: "not_undoable" } });
window.__fake["GET /setup/api/activity"] = () => ({ json: { events: [
  row(3, "spool.moved", { type: "spool", id: "212", name: "PETG Orange" }),
  row(2, "printer.removed", { type: "printer", id: "P-gone", name: "Old printer" }),
  row(1, "backup.finished", { type: "hub", id: "", name: "Hub" })] } });
"""  # transport control: three activity events with no action (a spool move, a removed printer, a backup)

DRIVE = """
location.hash = "#logs";
await pageUp();
await unlockWithCode();
await until(() => $$(".coll--activity .coll__item").length === 3, "the three activity rows");
const links = $$(".coll--activity .coll__item").map((r) => { const a = $('[data-col="thing"] a', r); return a ? a.getAttribute("href") : null; });
return { links };
"""  # page script: opens Logs > Activity and reads the link of each row's thing


def test_an_activity_row_links_to_its_subject_when_it_has_one(hub, tmp_path):
    out = drive(hub, tmp_path, "x0391", DRIVE, ARM)
    assert out["links"] == ["#spools/212", None, None], out
