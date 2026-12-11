"""MR-AT-X0130: when two reads of a printer's live panel overlap, the older answer arriving last does not replace the newer one
(RTA-X0130). Real Hub page, the page's own live panel. Transport controls: the panel's live route is answered by the test (a
real printer is needed otherwise) and its answers are held, then released newest first, as a slow network does."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM = """
let n = 0;
window.__hold["GET /setup/api/printers/S1/live"] = [];
window.__fake["GET /setup/api/printers/S1/live"] = () => {
  n += 1;
  return { json: { state: n === 1 ? "offline" : "connected", name: "Test printer", status: {} } };
};
"""  # transport controls: the first read is answered "offline", every later one "connected"; all answers wait for the test

DRIVE = """
location.hash = "#printers";
await pageUp();
const panel = globalThis.printerLive({ serial: "S1", name: "Test printer", family: "bambu" });
document.body.append(panel);
const held = window.__hold["GET /setup/api/printers/S1/live"];
await until(() => held.length >= 1, "the first live read");
document.dispatchEvent(new Event("visibilitychange"));      // the page shown again: the panel reads at once, the first read still pending
await until(() => held.length >= 2, "the second live read");
held[1]();                                                   // the newer read answers first ("connected")
await until(() => $(".plive__state", panel).textContent.includes(SW.status("connected").textContent.trim()), "the newer answer");
held[0]();                                                   // then the older one ("offline") arrives
await sleep(500);
const shown = $(".plive__state", panel).textContent.trim();
panel.stop();
return { shown, connected: SW.status("connected").textContent.trim(), offline: SW.status("offline").textContent.trim() };
"""  # page script: two overlapping live reads released newest first, then what the panel shows


def test_an_older_live_answer_does_not_replace_a_newer_one(hub, tmp_path):
    out = drive(hub, tmp_path, "x0130", DRIVE, ARM)
    assert out["shown"].startswith(out["connected"]) and out["offline"] not in out["shown"], out
