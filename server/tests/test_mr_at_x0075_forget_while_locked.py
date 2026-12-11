"""MR-AT-X0075: "Forget printer" pressed while the page is locked reaches the printer's real serial once the code is entered, not the
stand-in serial ("locked-0") a locked page draws (RTA-X0075). Real Hub page. Transport control: the forget route is answered by
the test (the test Hub's printers must stay), the request it receives is what the test reads."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM = """
const prev = window.fetch;
window.__forgets = [];
window.fetch = (input, init) => {
  const u = new URL(typeof input === "string" ? input : input.url, location.href);
  if (u.pathname.startsWith("/setup/api/printers/") && u.pathname.endsWith("/forget")) {
    window.__forgets.push(u.pathname);
    return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } }));
  }
  return prev(input, init);
};
"""  # transport control: the forget route is answered by the test and its address kept

DRIVE = """
location.hash = "#printers";
await pageUp();
await until(() => S.printers && S.printers.list.length, "the printer list");
const row = S.printers.list.find((p) => p.family === "bambu") || S.printers.list[0];
const stand = { serial: row.serial, serial_hash: row.serial_hash, name: row.name, family: row.family };
const m = await import("/setup/setup_printers_actions.js");
const box = document.createElement("div");
document.body.append(box);
m.forgetPrinter(stand, box, "bambu");
const ask = await until(() => $("dialog[open]"), "the question");
btnIn(ask, T("printers_forget")).click();
const dlg = await until(() => { const d = $$("dialog[open]").find((x) => x.querySelector("input[name=code]")); return d || null; }, "the unlock dialog");
const input = dlg.querySelector("input[name=code]");
input.value = "__CODE__"; input.dispatchEvent(new Event("input", { bubbles: true }));
(btnIn(dlg, T("unlock_continue")) || btnIn(dlg, T("unlock_button"))).click();
await until(() => window.__forgets.length, "the forget request");
const real = S.printers.list.map((p) => p.serial);
return { stand: stand.serial, sent: window.__forgets, real };
"""  # page script: Forget on a locked row, the code typed in the unlock dialog, the address of the request read back


def test_forget_while_locked_reaches_the_real_serial(hub, tmp_path):
    out = drive(hub, tmp_path, "x0075", DRIVE, ARM)
    assert out["stand"].startswith("locked-"), "the page was not locked when the row was drawn: " + str(out)
    assert out["sent"] and "locked-" not in out["sent"][0], "forget went to the stand-in serial: " + str(out)
    assert out["sent"][0].startswith("/setup/api/printers/") and out["sent"][0].endswith("/forget"), out
