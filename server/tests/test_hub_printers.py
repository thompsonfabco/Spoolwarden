"""The Printers section of the Hub page (the design, Hub page): the page audit of the collection, an open row and both
drawers (AUT-5, through tests/aut5_run.mjs), and the section pressed in a real headless browser through tests/page_drive.mjs:
mapping progress and Stop that stay, addresses and serials that follow the lock, drawers in every look, and nothing typed left
behind. The page is served with the data of test_hub_page_audit.py plus printers in each state. The same skip rules as the
page audit: no Node 22 or no browser is a skip (a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from spoolwarden import api, pairing, setup_page
from spoolwarden.bridge import mapping as bridge_mapping, registry, status as bridge_status, tlspin
from spoolwarden.bridge.klipper import detect, manager as klipper_manager
from spoolwarden.profiles import statexml

from test_hub_page_audit import _missing, _node, _run, _serve, hub_app  # noqa: F401
from test_hub_presets_ui import AsHttps, T, _drive
from test_hub_printer_live import StubKlipper
from test_setup_page import CODE, STATIC, FakeManager
from test_setup_printer_states import _klipper_status

X1 = "00M00A000000001"
MINI = "01P00A000000002"
X1_REPORT = {"gcode_state": "IDLE", "subtask_name": "", "mc_percent": 0, "mc_remaining_time": 0, "layer_num": 0, "total_layer_num": 0,
             "ams": {"tray_now": "1", "ams": [{"id": "0", "tray": [
                 {"id": str(i), "tray_type": t, "tray_color": c, "tray_info_idx": "GFA00"} for i, (t, c) in enumerate(
                     [("PLA", "47C1A8FF"), ("PLA", "F5C242FF"), ("PETG", "2B2B2EFF"), ("", "")])]}]}}


class _Manual:
    """The mapping drawer's session: A1 confirmed, A2 asked, the printer reports A2 loaded."""
    session = {"session": "s1", "open": True, "dual_nozzle": False, "reports_loads": True, "offer_report": False,
               "step": {"position": {"id": "a2", "label": "A2"}, "say": "Load A2 to the nozzle, then wait.",
                        "seen": {"reported": {"ams_id": 0, "tray_id": 1}, "reported_label": "A2", "nozzle": None, "nozzle_reported": False, "settled": True},
                        "ask": "The printer now reports A2 loaded. Is that the A2 you loaded?"},
               "positions": [{"id": "a1", "label": "A1", "status": "confirmed", "reported_label": "A1", "nozzle": None, "at": None},
                             {"id": "a2", "label": "A2", "status": "pending", "reported_label": None, "nozzle": None, "at": None},
                             {"id": "a3", "label": "A3", "status": "by_hand", "reported_label": "A3", "nozzle": None, "at": None},
                             {"id": "a4", "label": "A4", "status": "skipped", "reported_label": None, "nozzle": None, "at": None}],
               "summary": "1 of 4 positions confirmed; 1 entered by hand (not checked by the printer); skipped: A4."}

    def __init__(self):
        self.starts = 0

    def view(self, serial):
        return self.session

    def start(self, serial):
        self.starts += 1
        return self.session

    def confirm(self, *args, **kwargs):
        return self.session

    skip = stop = confirm


class _Mapper:
    """The server's slot mapper as the page sees it: idle, `state = "running"` for a mapping in progress (Stop ends it), and a
    report that takes a moment and ends the printer's reason for one."""

    def __init__(self):
        self.manual = _Manual()
        self.state = "none"
        self.reports = 0

    def running(self, serial):
        return self.state == "running" and serial == X1

    def view(self, serial):
        if self.state == "running":
            return {"state": "running", "step": "step 2 of 4"}
        return {"state": self.state, "slots": [{"label": "A1"}, {"label": "A2"}], "problems": [], "notes": []}

    def abort(self, serial, pending=False):
        self.state = "done"

    def report(self, serial):
        import time
        self.reports += 1
        time.sleep(0.4)             # long enough for a second press to land
        d = bridge_mapping._dir(serial)
        status = statexml.read(d / bridge_mapping.STATUS_FILE)
        status.pop("report_wanted", None)
        statexml.write(d / bridge_mapping.STATUS_FILE, status, mode=0o600)
        return {"name": "printer-report-1.xml", "xml": "<report/>", "live": True}


@pytest.fixture
def mapper():
    return _Mapper()


@pytest.fixture
def printers_hub(monkeypatch, request, mapper):
    """The Hub page with printers in each state: Workshop X1 (connected, four slots), Garage Voron (connected, two tool
    slots), Study A1 mini (offline, its last mapping says a report would help) and a Klipper printer a scan found."""
    real = api.create_app
    monkeypatch.setattr(api, "create_app", lambda *a, **k: real(*a, **{**k, "mapper": mapper}))
    app, port = request.getfixturevalue("hub_app")
    registry.upsert(registry.Printer(MINI, "Study A1 mini", "A1M", "192.0.2.41", "12345678", True))
    registry.detected_klipper("192.0.2.57", 7125, "mainsailos")
    d = bridge_mapping._dir(MINI)
    d.mkdir(parents=True, exist_ok=True)
    (d / bridge_mapping.STATUS_FILE).write_text(json.dumps({"state": "failed", "job_id": "j1", "step": "", "problems": [], "notes": [],
                                                           "report_wanted": "job_failed", "finished": 1.0}), encoding="utf-8")
    voron = next(p for p in registry.load().values() if p.family == "klipper" and p.configured)
    klipper = _klipper_status()
    klipper["ams"][0]["slots"].append({"slot": 1, "label": "T1", "type": "TPU", "color_hex": "2255CC", "present": True, "active": False, "spool": None})
    held = {X1: bridge_status.summarize(X1_REPORT, [], printer_name="Workshop X1", model="X1C"), voron.serial: klipper}

    def status(self, serial):
        if serial not in held:
            raise KeyError(serial)          # an offline printer has no held report
        return held[serial]

    monkeypatch.setattr(FakeManager, "state", lambda self, serial: "offline" if serial == MINI else "connected", raising=False)
    monkeypatch.setattr(FakeManager, "status", status, raising=False)
    monkeypatch.setattr(tlspin, "leaf_fp", lambda host, port: (_ for _ in ()).throw(OSError("no route")))      # a test needs no network
    serials = {"192.0.2.77": "01P00A000000009", "192.0.2.79": "01P00A000000010"}
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "setup_serial", serials.get)
    running = _serve(AsHttps(app), port)
    try:
        yield running.url + "/setup", voron.serial
    finally:
        running.stop()


def _printer_views(voron: str) -> str:
    return ",".join(["#printers", f"#printers/{X1}", f"#printers/{voron}", f"#printers/{MINI}", f"#printers/{X1}/reports", f"#printers/{X1}/load-map"])


def test_printers_rows_expansions_and_both_drawers_pass_the_audit(printers_hub):
    """The collection, a Bambu Lab row open, a Klipper row open, an offline row with its problem line, the Map by loading
    filament drawer and the Saved reports drawer. The three cards rebuilds (Add a printer, Find Klipper printers, the
    add-on) are in the page and keep their findings, which tests/allowlists/aut5_hub/ lists; nothing else may be found."""
    url, voron = printers_hub
    views = _printer_views(voron)
    run = _run("--url", url, "--views", views, "--settle", "500")
    assert run.returncode in (0, 1), run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["views"] == len(views.split(",")) * 2 * 2
    found = [(r["view"], r["width"], r["scheme"], f["check"], f["where"], f["detail"]) for r in out.get("report", [])
             for f in r["findings"] if "section.card" not in f["where"]]
    assert not found, "\n".join(map(str, found))


def test_printers_do_not_scroll_sideways_at_320_px_in_a_wide_font(monkeypatch, printers_hub):
    """As Devices and Flash: DejaVu is wider than the fonts of a Windows machine, and a long host name is what a CI runner has."""
    monkeypatch.setattr(pairing, "short_hostname", lambda: "runnervm8axu0")
    url, voron = printers_hub
    fonts = ["--font-dir", os.environ["AUT5_FONT_DIR"]] if os.environ.get("AUT5_FONT_DIR") else ["--wide-font"]
    run = _run("--url", url, "--views", _printer_views(voron), "--widths", "320", "--settle", "500", *fonts)
    assert run.returncode in (0, 1), run.stdout + run.stderr
    found = [(r["view"], r["scheme"], f["detail"]) for r in json.loads(run.stdout).get("report", [])
             for f in r["findings"] if f["check"] in ("sideways scroll", "horizontal page scroll")]
    assert not found, found


PRE = """const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) { for (let i = 0; i < 300; i++) { const v = look(); if (v) return v; await sleep(100); } throw new Error("waited for " + what); }
const $ = (s, root = document) => root.querySelector(s);
const text = (el) => (el ? el.textContent.trim().replace(/\\s+/g, " ") : null);
const rowOf = (name) => [...document.querySelectorAll(".coll--printers .coll__item")].find((i) => i.querySelector(".coll__title") && text(i.querySelector(".coll__title")) === name);
const stopIn = (it) => it && [...it.querySelectorAll(".coll__row--note .result button")].find((b) => text(b) === "Stop");
await until(() => $("main") && !$(".chip--lock .skeleton__line"), "the page and the lock");
"""
UNLOCK = 'SW.setLock("unlocked", { code: "__CODE__" }); await until(() => S && !S.printers_redacted, "unredacted printers"); await sleep(50);\n'


def test_mapping_progress_and_stop_stay_through_a_test_result_and_leaving_the_section(printers_hub, mapper, tmp_path):
    mapper.state = "running"
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the row");
await until(() => stopIn(rowOf("Workshop X1")), "the progress and Stop");
const progress = text($(".coll__row--note .result[data-state=run]", rowOf("Workshop X1")));
rowOf("Workshop X1").querySelector('[data-col="actions"] .actions button').click();         // Test connection
const box = () => [...rowOf("Workshop X1").querySelectorAll(".coll__row--note .result")].pop();
await until(() => box().dataset.state && box().dataset.state !== "run" && text(box()), "the test result");
const result = { progress, test: text(box()), afterTest: !!stopIn(rowOf("Workshop X1")) };
location.hash = "#overview";
await until(() => !rowOf("Workshop X1"), "the other section");
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the row again");
result.afterReturn = !!(await until(() => stopIn(rowOf("Workshop X1")), "Stop after returning"));
result.rowShown = !rowOf("Workshop X1").querySelector(".coll__row--note").hidden;
// Stop checks the setup code through the helper, whose lockout file is not locked between threads on Windows (no flock): a request that
// meets another one there is refused with "the setup helper failed", and the progress and Stop rightly stay. Press Stop again then.
result.refusals = 0;
stopIn(rowOf("Workshop X1")).click();
let pressed = Date.now();
while (stopIn(rowOf("Workshop X1")) && Date.now() - pressed < 20000) {
  await sleep(100);
  if (box().dataset.state === "bad" && Date.now() - pressed > 2500 && stopIn(rowOf("Workshop X1"))) { result.refusals++; pressed = Date.now(); stopIn(rowOf("Workshop X1")).click(); }
}
try { await until(() => !stopIn(rowOf("Workshop X1")), "the end of the mapping"); } catch (e) {
  throw new Error(e.message + " " + JSON.stringify({ lock: SW.lock.state, mapping, dialogs: [...document.querySelectorAll("dialog[open]")].map((d) => text(d).slice(0, 80)),
    box: text(box()), prog: text($(".coll__row--note .result", rowOf("Workshop X1"))) }));
}
await until(() => text(box()).startsWith("Mapped"), "the end said (a result is written a moment after it is set)");
result.end = text(box());
result.progressGone = !$(".coll__row--note .result[data-state=run]", rowOf("Workshop X1"));
return result;
""")
    assert page["progress"].startswith("Mapping") and "step 2 of 4" in page["progress"], page      # (the page's text comes back in the console's code page)
    assert page["test"] and page["afterTest"] is True and page["afterReturn"] is True and page["rowShown"] is True, page
    assert page["end"].startswith(T("printers_mapped", slots="A1, A2")) and page["progressGone"] is True, page
    assert mapper.state == "done"


LOCK_SCRIPT = PRE + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const list = () => $(".printers-list");
const names = ["Workshop X1", "Garage Voron", "Study A1 mini"];
const secrets = ["00M00A000000001", "01P00A000000002", "192.0.2.40", "192.0.2.41", "voron.example.com", "192.0.2.57"];
const leaks = () => { const html = list().outerHTML; return secrets.filter((s) => html.includes(s)); };
const out = { startLocked: SW.lock.state, lockedAtStart: leaks() };
SW.setLock("unlocked", { code: "__CODE__" });
await until(() => leaks().length >= 5, "the addresses after Unlock");
out.unlocked = leaks();
out.unlockedHidden = list().textContent.includes("Hidden while locked");
out.hrefUnlocked = rowOf("Workshop X1").querySelector(".coll__title").getAttribute("href");
SW.setLock("locked");
await until(() => !leaks().length, "the addresses to go after Lock now");
out.locked = leaks();
out.lockedHidden = list().textContent.includes("Hidden while locked");
out.lockedAttrs = [...list().querySelectorAll("[data-id], [data-sort], [href], [id], [aria-controls], [aria-labelledby], [name]")].map((e) =>
  ["data-id", "data-sort", "href", "id", "aria-controls", "aria-labelledby", "name"].map((a) => e.getAttribute(a)).filter(Boolean).join(" ")).join(" | ");
out.lockedExpanded = rowOf("Workshop X1").querySelector(".coll__expand").getAttribute("aria-expanded");
// a test result read back while Locked has no address in it
const { hubText } = await import("/setup/setup_core.js");
const { klipperOf, lockedNow, scrub } = await import("/setup/setup_printers_actions.js");
__TEST_RESULT__
const bambu = { family: "bambu", ip: "192.0.2.40", serial: "00M00A000000001", name: "Workshop X1" };
const klip = { family: "klipper", host: "voron.example.com", port: 7125, serial: "k1", name: "Garage Voron" };
out.results = [
  testResult(bambu, { text: "192.0.2.40 answers; its certificate matches the pinned one", reachable: true })[0],
  testResult(bambu, { text: "no answer from 192.0.2.40:8883 (TimeoutError): check that it is on", reachable: false })[0],
  testResult(bambu, { text: "something else about 192.0.2.40", reachable: false })[0],
  testResult(klip, { text: "Moonraker at voron.example.com:7125 answers; Klipper is ready", reachable: true })[0],
];
SW.setLock("unlocked", { code: "__CODE__" });
await until(() => leaks().length >= 5, "the addresses after Unlock again");
out.again = leaks();
out.againHidden = list().textContent.includes("Hidden while locked");
return out;
"""


def test_lock_now_hides_addresses_and_serials_and_unlock_shows_them(printers_hub, tmp_path):
    url, _ = printers_hub
    actions = (STATIC / "setup_printers_actions.js").read_text(encoding="utf-8")
    i = actions.index("function testResult(p, r) {")
    test_result_js = actions[i:actions.index("\nconst lastTest =", i)]
    page = _drive(url, tmp_path, LOCK_SCRIPT.replace("__TEST_RESULT__", test_result_js))
    assert page["startLocked"] == "locked" and page["lockedAtStart"] == [], page
    assert len(page["unlocked"]) >= 5 and page["unlockedHidden"] is False, page
    assert page["hrefUnlocked"].startswith("#printers/"), page
    assert page["locked"] == [] and page["lockedHidden"] is True, page            # in the text and in every attribute
    assert not any(s in page["lockedAttrs"] for s in ("00M00A000000001", "192.0.2", "voron.example.com")), page["lockedAttrs"]
    assert page["lockedExpanded"] == "false"
    assert page["results"][0] == T("printers_result_locked_bambu_pinned")
    assert page["results"][1] == T("printers_result_locked_bambu_none", error_type="TimeoutError")
    assert "192.0.2.40" not in page["results"][2] and "voron.example.com" not in page["results"][3], page["results"]
    assert page["results"][3] == T("printers_result_locked_klipper_ok", state="ready")
    assert len(page["again"]) >= 5 and page["againHidden"] is False, page


def test_a_deep_link_to_a_printer_opens_its_row_while_locked_without_the_serial_in_the_page(printers_hub, tmp_path):
    """Locked, #printers/<serial> still opens the row and sets the title, as typed: the address stays as the person wrote it, and
    nothing this script draws carries the serial (an id, a data-id, a link); Unlock leaves the row open."""
    url, _ = printers_hub
    page = _drive(url + f"#printers/{X1}", tmp_path, PRE + """
await until(() => rowOf("Workshop X1"), "the rows");
const open = () => rowOf("Workshop X1").querySelector(".coll__expand").getAttribute("aria-expanded");
await until(() => open() === "true", "the row to open while Locked");
const out = { locked: SW.lock.state, openLocked: open(), hash: location.hash, title: document.title,
  leaks: $(".printers-list").outerHTML.includes("00M00A000000001") };
SW.setLock("unlocked", { code: "__CODE__" });
await sleep(500);
out.openUnlocked = open();
out.hashUnlocked = location.hash;
return out;
""")
    assert page["locked"] == "locked" and page["openLocked"] == "true" and page["hash"] == f"#printers/{X1}", page
    assert page["title"].startswith("Workshop X1") and page["leaks"] is False, page
    assert page["openUnlocked"] == "true" and page["hashUnlocked"] == f"#printers/{X1}", page


DRAWERS = PRE + """
document.documentElement.setAttribute("data-look", "__LOOK__");
""" + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const out = { profile: SW.profile().detail };
const open = () => $("dialog[open] .detail--drawer");
for (const [what, title] of [["reports", "__REPORTS__"], ["load-map", "__LOAD__"]]) {
  location.hash = "#printers/00M00A000000001/" + what;
  const region = await until(open, "the " + what + " drawer");
  out[what] = { title: text($(".detail__title", region)), visible: !!region.getClientRects().length, hash: location.hash };
  $(".detail__close", region).click();
  for (let i = 0; i < 100 && (open() || $(".detail--drawer")); i++) {          // a mapping that is running asks first: Stop it
    const yes = $('dialog[open]:not(.dialog--drawer) [data-action="confirm"]');
    if (yes) yes.click();
    await sleep(100);
  }
  await until(() => !open() && !$(".detail--drawer"), "the " + what + " drawer to close");
  out[what].after = location.hash;
  out[what].left = document.querySelectorAll(".detail--drawer, dialog.dialog--drawer").length;
}
return out;
"""


@pytest.mark.parametrize("look", ["console", "workbench", "palette", "panes"])
def test_both_drawers_open_and_close_in_every_look(printers_hub, tmp_path, look):
    url, _ = printers_hub
    reports, load = T("printers_reports_title", name="Workshop X1"), T("printers_load_title", name="Workshop X1")
    page = _drive(url, tmp_path, DRAWERS.replace("__LOOK__", look).replace("__REPORTS__", reports).replace("__LOAD__", load))
    assert page["reports"]["title"] == reports and page["load-map"]["title"] == load, page
    for what in ("reports", "load-map"):
        assert page[what]["visible"] is True and page[what]["hash"] == f"#printers/{X1}/{what}", page
        assert page[what]["after"] == f"#printers/{X1}" and page[what]["left"] == 0, page


def test_no_secret_typed_in_a_drawer_stays_in_the_page_after_it_closes(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const open = () => $("dialog[open] .detail--drawer");
const ids = [];
let field = null;
for (let n = 0; n < 2; n++) {
  location.hash = "#printers/00M00A000000001/reports";
  const region = await until(open, "the drawer");
  ids.push([...document.querySelectorAll("[id]")].map((e) => e.id).filter((i) => i.startsWith("drawer-")));
  field = document.createElement("input");           // what a form in a drawer holds: a secret typed and not sent
  field.type = "password"; field.value = "hunter2-" + n;
  $(".drawer__body", region).append(field);
  $(".detail__close", region).click();
  await until(() => !open() && !$(".detail--drawer") && location.hash === "#printers/00M00A000000001", "the drawer to close and go");
}
return { ids, value: field.value, left: [...document.querySelectorAll("input[type=password]")].filter((i) => i.value).length,
  drawers: document.querySelectorAll(".detail--drawer").length };
""")
    assert page["value"] == "" and page["left"] == 0 and page["drawers"] == 0, page
    assert all(len(set(i)) == len(i) for i in page["ids"]) and page["ids"][0] == page["ids"][1], page      # no id repeats


def test_a_double_press_on_collect_a_report_and_on_map_by_loading_filament_sends_one_request(printers_hub, mapper, tmp_path):
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Study A1 mini"), "the rows");
const button = () => $(".printers-problem button", rowOf("Study A1 mini"));
const before = !!button();
const b = button(); b.click(); b.click();
await until(() => /Report saved: printer-report-1.xml/.test(text([...rowOf("Study A1 mini").querySelectorAll(".coll__row--note .result")].pop())), "the report said");
await sleep(300);
const out = { before, problemAfter: !!$(".printers-problem", rowOf("Study A1 mini")) };
const x1 = rowOf("Workshop X1"), map = [...x1.querySelectorAll(".detail button")].find((e) => text(e) === "Map by loading filament");
map.click(); map.click();
await until(() => $("dialog[open] .detail--drawer"), "the drawer");
await sleep(300);
return out;
""")
    assert page["before"] is True and page["problemAfter"] is False, page          # "Needs a look" ends with the report
    assert mapper.reports == 1, mapper.reports
    assert mapper.manual.starts == 1, mapper.manual.starts


# ---------------------------------------------------------------- Printers add: Add a printer, Find Klipper printers, Klipper add-on

PRINTERS_PRELUDE = """
  const until = async (what, f, ms = 10000) => {
    for (let t = 0; t < ms && !f(); t += 100) await new Promise((r) => setTimeout(r, 100));
    if (!f()) throw new Error("Printers: " + what + " :: lock=" + SW.lock.state);
  };
  const quiet = () => until("the page did not finish its first reads", () => !document.querySelector(".chip--lock .skeleton__line")
    && !document.querySelector('[aria-busy="true"]:not(button)'));
  const unlock = async () => { await quiet(); SW.setLock("unlocked", { code: %r }); };
""" % CODE

# the drawer opens from its address; Add with nothing typed shows the field's own error, then a refusal of the Hub shows at its field
ADD_DRAWER = """(async () => {""" + PRINTERS_PRELUDE + """
  await unlock();
  await until("no Add a printer drawer", () => document.querySelector(".detail--drawer .printers-add"));
  const drawer = document.querySelector(".detail--drawer");
  const button = (label) => [...drawer.querySelectorAll(".detail__foot .btn:not([hidden])")].find((b) => b.textContent.trim() === label);
  button("Next").click();
  button("Next").click();
  await until("no error at an empty address", () => drawer.querySelector('.field[data-state="error"] .field__error:not([hidden])'));
  const set = (name, v) => { const c = drawer.querySelector('[name="' + name + '"]'); c.value = v; c.dispatchEvent(new Event("input", { bubbles: true })); };
  set("address", "192.0.2.77"); set("access_code", "12345678");
  const real = window.fetch;
  window.fetch = (u, o) => (String(u).endsWith("/api/printers") && o && o.method === "POST"
    ? Promise.resolve(new Response(JSON.stringify({ error: "the printer at 192.0.2.77 names itself 01P00A000000009, not 00M00A000000001: check the address", field: "address" }),
      { status: 400, headers: { "Content-Type": "application/json" } })) : real(u, o));
  button("Next").click();
  button("Add printer").click();
  await until("no refusal at the address field", () => /calls itself/.test(drawer.querySelector('[name="address"]').closest(".field").innerText));
  if (document.activeElement !== drawer.querySelector('[name="address"]')) throw new Error("Printers: the refused field is not focused");
  window.fetch = real;
})()"""

SCAN_AND_ADDON = """(async () => {""" + PRINTERS_PRELUDE + """
  %s
  await until("no Find Klipper printers card", () => document.querySelector(".printers-tools .btn"));
  const tools = document.querySelector(".printers-tools");
  %s
})()"""

FIND_RESULTS = SCAN_AND_ADDON % ("await unlock();", """
  const scan = [...tools.querySelectorAll(".btn")].find((b) => b.textContent.trim() === "Scan");
  scan.click();
  await until("no scan result", () => /Found on 192[.]168[.]1[.]0[/]24/.test(tools.innerText));
  if (![...tools.querySelectorAll(".btn")].some((b) => b.textContent.trim() === "Use this printer")) throw new Error("Printers: no Use this printer in the result");
  await until("the found group did not take the new printer", () => document.querySelectorAll(".printers-found .coll__item").length >= 2);
""")

ADDON_COMMANDS = SCAN_AND_ADDON % ("await quiet();", """
  [...tools.querySelectorAll(".btn")].find((b) => b.textContent.trim() === "Show the commands").click();
  await until("no commands", () => tools.querySelector(".code__text") && tools.querySelector('.printers-addon [data-action="copy"]'));
  if (!tools.querySelector(".code__text").textContent.includes("sha256sum")) throw new Error("Printers: the commands are not shown");
""")


@pytest.fixture
def klipper_tools(monkeypatch, printers_hub):
    from spoolwarden import klipper_cli, setup_page
    from spoolwarden.bridge.klipper import discovery
    from spoolwarden.setup_console import printers_tab
    monkeypatch.setattr(printers_tab, "SCAN_GAP", 0)
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "CHECK_GAP", 0)      # the passes of one run read the commands a few seconds apart
    monkeypatch.setattr(discovery, "scan", lambda net, port=7125: [("192.0.2.57", 7125), ("192.0.2.58", 7125)])
    monkeypatch.setattr(discovery, "own_subnet", lambda: __import__("ipaddress").ip_network("192.168.1.0/24"))
    monkeypatch.setattr(klipper_cli, "pack_info", lambda v, cfg: {"version": "0.4.3", "sha256": "ab", "url": "u", "lines": [
        "curl -fsSLo fk-printer-pack.tar.gz https://example.invalid/releases/download/v0.4.3/fk-printer-pack.tar.gz",
        'echo "abababababababababababababababababababababababababababababababab  fk-printer-pack.tar.gz" | sha256sum -c - && tar xzf fk-printer-pack.tar.gz']})
    return printers_hub[0]


def _printers_run(url: str, view: str, ready: str, wide: bool):
    args = ["--url", url, "--views", view, "--settle", "500", "--ready", ready]
    if wide:
        args += ["--widths", "320", *(["--font-dir", os.environ["AUT5_FONT_DIR"]] if os.environ.get("AUT5_FONT_DIR") else ["--wide-font"])]
    run = _run(*args)
    assert run.returncode == 0, run.stdout + run.stderr      # no allow-list: nothing of these cards is allowed
    assert json.loads(run.stdout)["views"] == (2 if wide else 4)


@pytest.mark.parametrize("wide", [False, True])
def test_the_add_a_printer_drawer_with_a_field_error_passes_the_audit(monkeypatch, printers_hub, wide):
    """The design, Hub page: the drawer from its address, Locked then Unlocked by the test, an empty address refused at the field and a Hub refusal at its field."""
    monkeypatch.setattr(pairing, "short_hostname", lambda: "runnervm8axu0")
    url, _ = printers_hub
    _printers_run(url, "#printers/add", ADD_DRAWER, wide)


@pytest.mark.parametrize("wide", [False, True])
def test_find_klipper_printers_results_pass_the_audit(monkeypatch, klipper_tools, wide):
    monkeypatch.setattr(pairing, "short_hostname", lambda: "runnervm8axu0")
    _printers_run(klipper_tools, "#printers/find", FIND_RESULTS, wide)


@pytest.mark.parametrize("wide", [False, True])
def test_the_klipper_add_on_commands_pass_the_audit_while_locked(monkeypatch, klipper_tools, wide):
    monkeypatch.setattr(pairing, "short_hostname", lambda: "runnervm8axu0")
    _printers_run(klipper_tools, "#printers", ADDON_COMMANDS, wide)


ADD_PRE = PRE + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const posts = [], probes = [], probeReplies = [], order = [], real = window.fetch;
let hold = null;                                    // a promise the Hub's answer to an add waits for
window.fetch = (u, o) => {
  const add = o && o.method === "POST" && /\\/setup\\/api\\/printers(\\/klipper)?$/.test(String(u));
  if (add) {
    order.push("save");
    posts.push([String(u).replace(/^.*\\/setup\\/api\\//, ""), JSON.parse(o.body)]);
  }
  if (o && o.method === "POST" && String(u).endsWith("/setup/api/printers/klipper/probe")) {
    order.push("probe");
    probes.push(JSON.parse(o.body));
    return Promise.resolve(Response.json({ reachable: probeReplies.shift() ?? true }));
  }
  return add && hold ? hold.then(() => real(u, o)) : real(u, o);
};
const open = () => $("dialog[open] .detail--drawer");
const setv = (root, name, v) => { const c = $('[name="' + name + '"]', root); c.value = v; c.dispatchEvent(new Event("input", { bubbles: true })); };
const addButton = () => [...document.querySelectorAll(".printers-head .page-head__actions .btn")].find((b) => text(b) === "Add a printer");
const openAdd = async () => { addButton().click(); return until(open, "the Add drawer"); };
const kind = (region, k) => { $('input[type=radio][value="' + k + '"]', region).click(); };
const typed = () => [...document.querySelectorAll("input[type=password]")].filter((i) => i.value).length;
const dup = () => { const ids = [...document.querySelectorAll("[id]")].map((e) => e.id), seen = new Set(); return ids.filter((i) => seen.size === seen.add(i).size); };
const footBtn = (region, label) => [...region.querySelectorAll(".detail__foot .btn:not([hidden])")].find((b) => text(b) === label);
const next = (region) => footBtn(region, "Next").click();
const later = async (region) => (await until(() => footBtn(region, "Later"), "the mapping step")).click();
const said = (name) => text([...rowOf(name).querySelectorAll(".coll__row--note .result")].pop());
const leftOver = () => ({ drawers: document.querySelectorAll(".detail--drawer, dialog.dialog--drawer").length, typed: typed(), dup: dup() });
"""


def test_checklist_opens_guided_add_and_the_existing_mapping_confirmation(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + """
const real = window.fetch;
let mapWrites = 0;
window.fetch = (u, init) => {
  if (String(u).endsWith("/setup/api/start")) return Promise.resolve(Response.json({ show: true, done: 0, total: 2,
    steps: [{ id: "printer", state: "next", target: "#printers/add" }, { id: "slots", state: "open", target: "#printers//map" }] }));
  if (init?.method === "POST" && String(u).endsWith("/map")) mapWrites++;
  return real(u, init);
};
location.hash = "#overview";
await refresh();
const add = await until(() => $('[data-action="start-go-printer"]'), "the checklist's Add a printer");
const addLabel = text(add);
add.click();
const drawer = await until(() => $("dialog[open] .printers-add"), "the add drawer");
const addHash = location.hash;
$(".detail__close", drawer.closest(".detail")).click();
await until(() => !$("dialog[open]"), "the add drawer to close");
location.hash = "#overview";
const map = await until(() => $('[data-action="start-go-slots"]'), "the checklist's Map slots");
map.click();
const confirm = await until(() => $("dialog[open] .dialog__title"), "mapping confirmation");
return { addLabel, addHash, mapTitle: text(confirm), mapHash: location.hash, mapWrites };
""")
    assert (page["addLabel"], page["addHash"]) == (T("printers_add"), "#printers/add"), page
    assert page["mapTitle"] == T("printers_map_title", name="Workshop X1"), page
    assert page["mapHash"] == "#printers" and page["mapWrites"] == 0, page


def test_adding_a_bambu_and_a_klipper_printer_sends_one_add_each_and_opens_the_new_row(printers_hub, tmp_path):
    """The design, Hub page: the path and body of each add, a double press that sends one, the drawer gone with nothing typed left in the page, and the
    new row open with its message; the second opening makes no id twice."""
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_PRE + """
const out = {};
let region = await openAdd();
out.hashOpen = location.hash;
next(region);
$("details", region).open = true;
out.bambuFields = ["address", "access_code", "serial"].map((n) => !!$('[name="' + n + '"]', region).offsetParent);
setv(region, "address", " 192.0.2.77 "); setv(region, "access_code", "12345678"); setv(region, "name", "Fresh P1"); setv(region, "serial", "01P00A000000009");
next(region);
const add = footBtn(region, "Add printer");
add.click(); add.click();
await sleep(50); add.click();
const map = await until(() => footBtn(region, "Map slots"), "the mapping step");
map.click();
const ask = await until(() => $("dialog[open]:not(.dialog--drawer)"), "the mapping confirmation");
out.map = text(ask);
$('[data-action="cancel"]', ask).click();
await until(() => !open() && rowOf("Fresh P1"), "the drawer to close and the new row");
await sleep(300);
const row = rowOf("Fresh P1");
await until(() => said("Fresh P1"), "its line");
out.bambu = { posts: posts.slice(), expanded: row.querySelector(".coll__expand").getAttribute("aria-expanded"), said: said("Fresh P1"), hash: location.hash, left: leftOver() };
posts.length = 0;
order.length = 0;
region = await openAdd();
out.second = dup();
kind(region, "klipper");
next(region);
out.klipperFields = ["host", "port", "api_key"].map((n) => !!$('[name="' + n + '"]', region).offsetParent);
out.bambuHidden = ["address", "access_code"].map((n) => !$('[name="' + n + '"]', region).offsetParent);
setv(region, "host", "192.0.2.88"); setv(region, "name", "Fresh Klipper"); setv(region, "api_key", "k-secret");
next(region);
const go = footBtn(region, "Add printer");
go.click(); go.click();
await later(region);
await until(() => !open() && rowOf("Fresh Klipper"), "the drawer to close and the Klipper row");
await sleep(300);
await until(() => said("Fresh Klipper"), "its line");
out.klipper = { posts: posts.slice(), probes, order, focused: document.activeElement.getAttribute("aria-label"),
  expanded: rowOf("Fresh Klipper").querySelector(".coll__expand").getAttribute("aria-expanded"), said: said("Fresh Klipper"), left: leftOver() };
return out;
""")
    assert page["hashOpen"] == "#printers/add" and page["bambuFields"] == [True, True, True], page
    assert page["bambu"]["posts"] == [["printers", {"address": "192.0.2.77", "access_code": "12345678", "name": "Fresh P1", "serial": "01P00A000000009", "require_certificate": True, "code": CODE}]], page
    assert page["bambu"]["expanded"] == "true" and page["bambu"]["said"].startswith(T("printers_added_connecting")), page
    assert page["bambu"]["hash"] == "#printers/01P00A000000009", page
    assert T("printers_map_title", name="Fresh P1") in page["map"], page
    assert page["bambu"]["left"] == {"drawers": 0, "typed": 0, "dup": []}, page
    assert page["second"] == [] and page["klipperFields"] == [True, True, True] and page["bambuHidden"] == [True, True], page
    assert page["klipper"]["posts"] == [["printers/klipper", {"host": "192.0.2.88", "port": "7125", "name": "Fresh Klipper", "api_key": "k-secret", "code": CODE}]], page
    assert page["klipper"]["order"] == ["probe", "save"], page
    assert page["klipper"]["probes"] == [{"host": "192.0.2.88", "port": "7125", "api_key": "k-secret", "code": CODE}], page
    assert page["klipper"]["focused"] == T("printers_test_name", name="Fresh Klipper"), page
    assert page["klipper"]["expanded"] == "true" and page["klipper"]["said"].startswith(T("printers_added_connecting")), page
    assert page["klipper"]["left"] == {"drawers": 0, "typed": 0, "dup": []}, page


def test_add_uses_a_found_klipper_and_needs_explicit_override_after_a_failed_probe(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_PRE + """
const region = await openAdd();
kind(region, "klipper");
next(region);
setv(region, "host", "192.0.2.56"); setv(region, "api_key", "key-for-another-printer");
footBtn(region, "Back").click();
$(".printers-add__found .btn", region).click();
await until(() => footBtn(region, "Back"), "details after using the found printer");
const host = $('[name="host"]', region), port = $('[name="port"]', region), key = $('[name="api_key"]', region);
const found = [host.value, port.value, key.value];
setv(region, "name", "Found Klipper"); setv(region, "api_key", "k-secret");
footBtn(region, "Back").click();
await until(() => !footBtn(region, "Back"), "the printer choice");
next(region);
const kept = [host.value, port.value, $('[name="name"]', region).value, key.value];
next(region);
probeReplies.push(false, false);
footBtn(region, "Add printer").click();
const retry = await until(() => footBtn(region, "Try again"), "the first failed test");
const failure = await until(() => text($(".detail__foot .result", region)), "the failure text");
const noSave = posts.length;
retry.click();
await until(() => probes.length === 2 && retry.getAttribute("aria-busy") !== "true", "the retry result");
const noRetrySave = posts.length;
footBtn(region, "Add anyway").click();
await later(region);
await until(() => !open() && !$(".detail--drawer") && rowOf("Found Klipper"), "the saved printer");
return { found, kept, failure, noSave, noRetrySave, order, posts, left: leftOver() };
""")
    assert page["found"] == ["192.0.2.57", "7125", ""], page
    assert page["kept"] == ["192.0.2.57", "7125", "Found Klipper", "k-secret"], page
    assert page["failure"].startswith(T("printer_guided_test_failed", address="192.0.2.57:7125")), page
    assert page["noSave"] == page["noRetrySave"] == 0, page
    assert page["order"] == ["probe", "probe", "save"], page
    assert page["posts"] == [["printers/klipper", {"host": "192.0.2.57", "port": "7125", "name": "Found Klipper", "api_key": "k-secret", "code": CODE}]], page
    assert page["left"] == {"drawers": 0, "typed": 0, "dup": []}, page


@pytest.mark.parametrize("look", ["palette", "panes"])
def test_later_focuses_test_connection_inside_the_new_printers_detail(printers_hub, tmp_path, look):
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_PRE + """
SW.setLook("__LOOK__");
const region = await openAdd();
kind(region, "klipper");
next(region);
setv(region, "host", "192.0.2.88"); setv(region, "name", "Fresh Klipper");
next(region);
footBtn(region, "Add printer").click();
await later(region);
const focused = await until(() => document.activeElement.matches('.detail [data-action="test-connection"]')
  && document.activeElement, "the detail's Test connection button");
const detail = focused.closest(".detail");
return { name: focused.getAttribute("aria-label"), inSheet: !!detail.closest("dialog[open]"),
  said: "__LOOK__" === "palette" ? await until(() => { const el = [...detail.querySelectorAll(".result")].find((e) => !e.closest(".plive") && text(e)); return el ? text(el) : null; }, "the added message in the sheet") : said("Fresh Klipper") };
""".replace("__LOOK__", look))
    assert page["name"] == T("printers_test_name", name="Fresh Klipper"), page
    assert page["inSheet"] == (look == "palette"), page
    assert page["said"].startswith(T("printers_added_connecting")), page


@pytest.mark.parametrize("note", ["The Klipper compatibility listener admits this printer now.",
                                  "k31 could not be found. To end that, run: sudo spoolwarden klipper-compat --follow"])    # as sent: a printer's name, a command
def test_the_console_shows_what_the_klipper_listener_did_for_a_new_printer(printers_hub, tmp_path, note):
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_PRE + """
const plain = window.fetch;
window.fetch = (u, o) => {       // the Hub's answer to the Klipper add carries the listener's note
  const answer = plain(u, o);
  return o && o.method === "POST" && String(u).endsWith("/setup/api/printers/klipper")
    ? answer.then(async (r) => Response.json({ ...(await r.json()), listener: "__NOTE__" })) : answer;
};
const region = await openAdd();
kind(region, "klipper");
next(region);
setv(region, "host", "192.0.2.88"); setv(region, "name", "Fresh Klipper");
next(region);
footBtn(region, "Add printer").click();
await later(region);
await until(() => !open() && rowOf("Fresh Klipper"), "the Klipper row");
await until(() => said("Fresh Klipper"), "its line");
return { said: said("Fresh Klipper") };
""".replace("__NOTE__", note))
    assert page["said"].startswith(T("printers_added_connecting")), page
    shown = T("printers_listener_note", note=note)
    assert shown in page["said"] and shown + "." not in page["said"], page


def test_page_menu_downloads_printers_csv_after_unlock(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const real = window.fetch, requests = [];
window.fetch = async (u, o) => {
  const r = await real(u, o);
  if (String(u).endsWith("/export/printers.csv")) {
    requests.push({ method: o.method, code: o.headers["X-Setup-Code"], status: r.status, csv: await r.clone().text() });
  }
  return r;
};
const files = [], click = HTMLAnchorElement.prototype.click;
HTMLAnchorElement.prototype.click = function () { if (this.download) files.push(this.download); else click.call(this); };
const menu = $('[aria-label="More actions for this page"]');
menu.click();
[...document.querySelectorAll('[role="menuitem"]')].find((b) => text(b) === "Download as CSV").click();
const ask = await until(() => $('dialog[open] input[type="password"]'), "the unlock prompt");
const before = requests.length;
ask.value = "__CODE__";
$('[data-action="confirm"]', ask.closest("dialog")).click();
await until(() => files.length, "the CSV download");
return { before, requests, files };
""")
    assert page["before"] == 0 and page["files"] == ["printers.csv"], page
    assert len(page["requests"]) == 1, page
    r = page["requests"][0]
    assert (r["method"], r["code"], r["status"]) == ("GET", CODE, 200), page
    assert r["csv"].startswith("name,kind,model,slot,spool\r\n") and "Workshop X1,bambu,X1C,A1," in r["csv"], page


def test_cancel_with_typed_values_asks_first_and_the_busy_drawer_says_wait(printers_hub, tmp_path):
    """The design, Hub page: Cancel with typed values asks to leave first (Stay keeps them; Leave sends nothing and leaves no secret in the page);
    Cancel while the Hub answers an add warns and keeps the drawer."""
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_PRE + """
const out = {};
let region = await openAdd();
next(region);
setv(region, "address", "192.0.2.78"); setv(region, "access_code", "87654321");
footBtn(region, "Cancel").click();
const ask = await until(() => $("dialog[open]:not(.dialog--drawer)"), "the leave-first ask");
out.ask = text(ask);
$('[data-action="cancel"]', ask).click();
await until(() => !$("dialog[open]:not(.dialog--drawer)"), "the ask to close");
out.stay = { open: !!open(), address: $('[name="address"]', region).value, code: $('[name="access_code"]', region).value };
footBtn(region, "Cancel").click();
$('[data-action="confirm"]', await until(() => $("dialog[open]:not(.dialog--drawer)"), "the second ask")).click();
await until(() => !open() && !$(".detail--drawer"), "the drawer to close");
out.leave = { posts: posts.length, hash: location.hash, left: leftOver() };
region = await openAdd();
out.second = dup();
next(region);
setv(region, "address", "192.0.2.79"); setv(region, "access_code", "12345678"); setv(region, "serial", "01P00A000000010");
let release; hold = new Promise((r) => { release = r; });
next(region);
footBtn(region, "Add printer").click();
await until(() => footBtn(region, "Cancel") && $('.detail__foot [aria-busy="true"]', region), "the add to be sent");
footBtn(region, "Cancel").click();
await until(() => text($(".detail__foot .result", region)), "the warning");
out.busy = { warning: text($(".detail__foot .result", region)), open: !!open(), asked: !!$("dialog[open]:not(.dialog--drawer)"), posts: posts.length };
release();
await later(region);
for (let i = 0; i < 300 && (open() || $(".detail--drawer")); i++) await sleep(100);   // until the closed drawer is gone too, as the leave step waits
out.end = { left: leftOver(), hash: location.hash, still: open() ? text(open()) : null };
return out;
""")
    count = T("form_leave_first", count=2, group=T("printers_add"))
    assert page["ask"].startswith(T("common_leave_title")) and T("form_leave_body", changes=count) in page["ask"], page
    assert page["stay"] == {"open": True, "address": "192.0.2.78", "code": "87654321"}, page
    assert page["leave"] == {"posts": 0, "hash": "#printers", "left": {"drawers": 0, "typed": 0, "dup": []}}, page
    assert page["second"] == [], page
    assert page["busy"]["warning"].startswith(T("common_busy_wait")), page      # the result line adds the time
    assert (page["busy"]["open"], page["busy"]["asked"], page["busy"]["posts"]) == (True, False, 1), page
    assert page["end"]["left"] == {"drawers": 0, "typed": 0, "dup": []}, page


ADD_LOOKS = PRE + """
document.documentElement.setAttribute("data-look", "__LOOK__");
""" + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const open = () => $("dialog[open] .detail--drawer");
const out = { profile: SW.profile().detail, opened: [] };
for (const how of ["button", "address"]) {
  if (how === "button") [...document.querySelectorAll(".printers-head .page-head__actions .btn")].find((b) => text(b) === "Add a printer").click();
  else location.hash = "#printers/add";
  const region = await until(open, "the Add drawer by " + how);
  out.opened.push({ how, title: text($(".detail__title", region)), visible: !!region.getClientRects().length, hash: location.hash, form: !!$(".printers-add", region) });
  $(".detail__close", region).click();
  await until(() => !open() && !$(".detail--drawer"), "the Add drawer to close");
  out.opened[out.opened.length - 1].after = location.hash;
  out.opened[out.opened.length - 1].left = document.querySelectorAll(".detail--drawer, dialog.dialog--drawer").length;
}
return out;
"""


@pytest.mark.parametrize("look", ["console", "workbench", "palette", "panes"])
def test_the_add_a_printer_drawer_opens_and_closes_in_every_look(printers_hub, tmp_path, look):
    url, _ = printers_hub
    page = _drive(url, tmp_path, ADD_LOOKS.replace("__LOOK__", look))
    assert [o["how"] for o in page["opened"]] == ["button", "address"], page
    for o in page["opened"]:
        assert o["title"] == T("printers_add") and o["visible"] is True and o["form"] is True and o["hash"] == "#printers/add", page
        assert o["after"] == "#printers" and o["left"] == 0, page


def test_the_klipper_add_on_caption_and_copy_sit_above_the_block_and_inside_the_page_at_320_px(klipper_tools, tmp_path):
    """The caption and Copy are not in the scrolling block: both are fully inside the page's width at 320 px."""
    page = _drive(klipper_tools, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => $(".printers-tools .btn"), "the cards");
[...document.querySelectorAll(".printers-tools .btn")].find((b) => text(b) === "Show the commands").click();
const addon = await until(() => $(".printers-addon .code__text") && $(".printers-addon"), "the commands");
const box = (e) => { const r = e.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; };
const block = $(".printers-addon .code");
return { width: document.documentElement.clientWidth, caption: box($(".code__caption", addon)), copy: box($('[data-action="copy"]', addon)),
  captionInBlock: block.contains($(".code__caption", addon)), copyInBlock: block.contains($('[data-action="copy"]', addon)),
  scroll: document.documentElement.scrollWidth };
""", width=320)
    assert page["captionInBlock"] is False and page["copyInBlock"] is False, page
    assert page["caption"][0] >= 0 and page["copy"][0] >= 0 and page["caption"][1] <= page["width"] and page["copy"][1] <= page["width"], page
    assert page["scroll"] <= page["width"], page


@pytest.mark.parametrize("answer, parts", [
    ({"version": "0.9.0"}, ["printers-addon__bar", "code"]),                                     # a published number
    ({"version": "0.8.2", "instead_of": "0.8.90"}, ["printers-addon__bar", "muted", "code"])])   # an unpublished one
def test_the_klipper_add_on_block_holds_no_missing_line(klipper_tools, monkeypatch, tmp_path, answer, parts):
    """The block's own child nodes: the browser writes a null handed to replaceChildren as the word."""
    from spoolwarden import klipper_cli
    monkeypatch.setattr(klipper_cli, "pack_info", lambda v, cfg: {**answer, "lines": ["sha256sum"]})
    page = _drive(klipper_tools, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => $(".printers-tools .btn"), "the cards");
[...document.querySelectorAll(".printers-tools .btn")].find((b) => text(b) === "Show the commands").click();
await until(() => $(".printers-addon .code__text"), "the commands");
return { parts: [...$(".printers-addon").childNodes].map((n) => (n.nodeType === 1 ? n.className : n.textContent)) };
""")
    assert page["parts"] == parts, page


# ---------------------------------------------------------------- phase 2: live view mounted in detailRegion, old link removed

def test_ev4b_removes_external_live_view_links_while_preserving_add_and_csv(printers_hub, tmp_path):
    """phase 2 removes liveUrl and both printers_live_view links while keeping Guided Add and Printers CSV."""
    js = (STATIC / "setup_printers.js").read_text(encoding="utf-8")
    assert "liveUrl" not in js and "printers_live_view" not in js and "/intake" not in js
    assert "printersMenu" in js and "openAddDrawer" in js
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + """
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const head = $(".printers-head");
const links = [...document.querySelectorAll(".printers-head a")].map((a) => text(a));
const addBtn = [...head.querySelectorAll("button")].some((b) => text(b) === "Add a printer");
const menuBtn = $('[aria-label="More actions for this page"]', head);
menuBtn.click();
const csv = [...document.querySelectorAll('[role="menuitem"]')].some((b) => text(b) === "Download as CSV");
return { links, addBtn, csv };
""")
    assert T("printers_live_view") not in page["links"], page
    assert page["addBtn"] is True and page["csv"] is True, page


def test_ev4b_mounts_printer_live_above_facts_and_stops_polling_and_camera_on_collapse_and_redraw(printers_hub, tmp_path):
    """phase 2 mounts window.printerLive(p) above facts(p, box), drops slotsBox/detailSlots, and stops polling and
    camera sessions cleanly on detail collapse, re-open and leaving the section, and keeps the live view across a lock redraw."""
    url, _ = printers_hub
    script = PRE + UNLOCK + """
const realFetch = window.fetch.bind(window);
const calls = [];
const livePayload = {
  summary: { gcode_state: "RUNNING", percent: 42 },
  state: "connected", family: "bambu", name: "Workshop X1",
  camera: { kind: "mjpeg" }, controls: { light: true },
  status: { gcode_state: "RUNNING", job: "benchy.3mf", percent: 42, layer: 80, total_layers: 190,
    remaining_min: 72, temps: { nozzle: [{ current: 220, target: 220 }], bed: { current: 55, target: 55 } },
    ams: [{ unit: 0, label: "AMS A", type_name: "AMS 2 Pro", slots: [
      { slot: 0, label: "A1", type: "PLA", color_hex: "2B2B2E", active: true, present: true,
        spool: { id: 7, name: "PolyTerra PLA", material: "PLA", color_hex: "2B2B2E", remaining_weight: 620 } }] }],
    hms: [], print_error: "", light: "on", notes: [] }
};
window.fetch = async (u, init) => {
  const s = String(u), m = (init && init.method) || "GET";
  if (/\\/setup\\/api\\/printers\\/[^/]+\\/(live|usage|camera\\/ticket|camera\\/close)/.test(s)) {
    calls.push(m + " " + s.replace(/^.*\\/setup\\/api\\//, ""));
    if (s.includes("/live")) return Response.json(livePayload);
    if (s.includes("/usage")) return Response.json({ entries: [] });
    if (s.includes("/camera/ticket")) return Response.json({ ticket: "t1", expires_in: 60 });
    if (s.includes("/camera/close")) return Response.json({ closed: true });
  }
  return realFetch(u, init);
};
Object.defineProperty(HTMLImageElement.prototype, "src", { configurable: true, get() { return this.getAttribute("data-src") || ""; }, set(v) { this.setAttribute("data-src", v); } });
if (typeof globalThis.printerLive !== "function") {
  await import("/setup/setup_printer_live.js");
}
const origLive = window.printerLive;
const created = [], stopped = [];
window.printerLive = function (p, ctx) {
  const el = origLive(p, ctx);
  created.push(p.serial);
  const origStop = el.stop;
  el.stop = () => { stopped.push(p.serial); if (origStop) origStop(); };
  return el;
};
location.hash = "#printers";
await until(() => rowOf("Workshop X1") && !S.printers_redacted, "the rows");
const x1 = rowOf("Workshop X1");
const det = () => x1.querySelector(".detail");
const liveCalls = () => calls.filter((c) => c === "GET printers/00M00A000000001/live").length;
const beforeOpen = { created: created.slice(), stopped: stopped.slice(), liveCalls: liveCalls() };
// Expand Workshop X1: .plive mounts above .kv, no .printers-slots, polling starts, camera opens
x1.querySelector(".coll__expand").click();
await until(() => liveCalls() >= 1 && det().querySelector(".plive__slot"), "live view poll");
const plive = det().querySelector(".plive"), kv = det().querySelector(".kv");
const orderOk = !!(plive && kv && (plive.compareDocumentPosition(kv) & Node.DOCUMENT_POSITION_FOLLOWING));
const view = rowViews.get("00M00A000000001");
const openState = {
  orderOk,
  hasSlotsBox: !!det().querySelector(".printers-slots"),
  detailSlotsUndefined: view && view.detailSlots === undefined,
  hasViewLive: !!(view && view.live === plive),
  hasRegionLive: !!(det()._live === plive),
};
$('[data-action="camera"]', plive).click();
await until(() => calls.includes("POST printers/00M00A000000001/camera/ticket"), "camera ticket");
// Collapse Workshop X1: live.stop() runs, camera/close fires, polling stops
const stopBeforeCollapse = stopped.length;
x1.querySelector(".coll__expand").click();
await until(() => stopped.length > stopBeforeCollapse, "live.stop on collapse");
await until(() => calls.includes("POST printers/00M00A000000001/camera/close"), "camera close on collapse");
const callsAtCollapse = liveCalls();
await sleep(2400);
const callsWhileCollapsed = liveCalls() - callsAtCollapse;
// Re-expand Workshop X1: fresh printerLive mounts and polling resumes
const createdBeforeReopen = created.length;
x1.querySelector(".coll__expand").click();
await until(() => created.length > createdBeforeReopen && liveCalls() > callsAtCollapse, "live resumed on reopen");
// Table redraw for a lock change (R83 22:10.3): the running live view is carried over by serial, neither stopped nor made again
const stopBeforeRedraw = stopped.length, createdBeforeRedraw = created.length;
const liveBeforeRedraw = det().querySelector(".plive");
SW.setLock("locked");
await until(() => rowOf("Workshop X1") !== x1, "the table redrawn");
const keptOnRedraw = { stopped: stopped.length - stopBeforeRedraw, created: created.length - createdBeforeRedraw,
  sameLive: rowOf("Workshop X1").querySelector(".plive") === liveBeforeRedraw && rowViews.get("00M00A000000001").live === liveBeforeRedraw };
// Leave section invokes live.stop() and stops polling
const stopBeforeLeave = stopped.length;
location.hash = "#overview";
await until(() => stopped.length > stopBeforeLeave, "live.stop on leaving printers");
const callsAtLeave = liveCalls();
await sleep(2400);
return { beforeOpen, openState, keptOnRedraw, callsWhileCollapsed, callsAfterLeave: liveCalls() - callsAtLeave,
  createdCount: created.length, stoppedCount: stopped.length };
"""
    page = _drive(url, tmp_path, script)
    assert page["beforeOpen"]["liveCalls"] == 0, page
    assert page["openState"] == {
        "orderOk": True, "hasSlotsBox": False, "detailSlotsUndefined": True,
        "hasViewLive": True, "hasRegionLive": True,
    }, page
    assert page["callsWhileCollapsed"] == 0, page
    assert page["callsAfterLeave"] == 0, page
    assert page["keptOnRedraw"] == {"stopped": 0, "created": 0, "sameLive": True}, page
    assert page["createdCount"] - len(page["beforeOpen"]["created"]) == 1 and page["stoppedCount"] == 4, page      # one made again on re-open; stopped: Workshop X1 on collapse, the three rows on leaving, none on the lock redraw


def test_ev4b_falls_back_to_slots_box_when_printer_live_is_undefined(printers_hub, tmp_path):
    """Before setup_printer_live.js is loaded (window.printerLive undefined), detailRegion keeps fallback slotsBox."""
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + """
window.printerLive = undefined;
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const x1 = rowOf("Workshop X1");
x1.querySelector(".coll__expand").click();
const det = await until(() => x1.querySelector(".detail:not([hidden])"), "the detail");
return { hasSlotsBox: !!det.querySelector(".printers-slots"), hasLive: !!det.querySelector(".plive") };
""")
    assert page == {"hasSlotsBox": True, "hasLive": False}, page


def test_guided_add_lists_found_bambu_and_adds_by_use_and_by_address(printers_hub, tmp_path):
    url, _ = printers_hub
    registry.detected("01P00A000000088", "192.0.2.88", "P1S", "Found P1S")
    page = _drive(url, tmp_path, ADD_PRE + """
const region = await openAdd();
const foundItems = [...region.querySelectorAll(".printers-add__found li")].map(text);
const useBambu = [...region.querySelectorAll(".printers-add__found li")].find((li) => text(li).includes("Found P1S")).querySelector(".btn");
useBambu.click();
await until(() => footBtn(region, "Back"), "bambu details after Use");
const prefilled = {
  family: $('[name="add-type"]:checked', region)?.value,
  address: $('[name="address"]', region).value,
  serial: $('[name="serial"]', region).value,
  name: $('[name="name"]', region).value,
};
setv(region, "access_code", "12345678");
next(region);
footBtn(region, "Add printer").click();
await later(region);
await until(() => !open() && rowOf("Found P1S"), "found Bambu added");
const region2 = await openAdd();
kind(region2, "bambu");
next(region2);
setv(region2, "address", "192.0.2.99");
setv(region2, "access_code", "87654321");
setv(region2, "name", "Manual P1S");
setv(region2, "serial", "01P00A000000099");
next(region2);
footBtn(region2, "Add printer").click();
await later(region2);
await until(() => !open() && rowOf("Manual P1S"), "manual Bambu added");
return { foundItems, prefilled, posts };
""")
    assert any("Found P1S" in item for item in page["foundItems"]), page
    assert any("192.0.2.57:7125" in item for item in page["foundItems"]), page
    assert page["prefilled"] == {"family": "bambu", "address": "192.0.2.88", "serial": "01P00A000000088", "name": "Found P1S"}, page
    assert page["posts"][0] == ["printers", {"address": "192.0.2.88", "access_code": "12345678", "name": "Found P1S", "serial": "01P00A000000088", "require_certificate": True, "code": CODE}], page
    assert page["posts"][1] == ["printers", {"address": "192.0.2.99", "access_code": "87654321", "name": "Manual P1S", "serial": "01P00A000000099", "require_certificate": True, "code": CODE}], page


def test_guided_add_shows_none_found_when_no_unconfigured_printers(printers_hub, tmp_path):
    url, _ = printers_hub
    for p in list(registry.load().values()):
        if not p.configured:
            registry.remove(p.serial)
    none_text = T("printer_guided_none")
    page = _drive(url, tmp_path, ADD_PRE + """
const region = await openAdd();
const ul = $(".printers-add__found", region);
const none = [...region.querySelectorAll(".printers-add__step p.muted")].find((el) => text(el) === """ + repr(none_text) + """);
return { foundHidden: ul.hidden, noneText: none ? text(none) : null, noneHidden: none ? none.hidden : null };
""")
    assert page == {"foundHidden": True, "noneText": none_text, "noneHidden": False}, page


def test_hls_camera_uses_hls_js_in_chromium(printers_hub, tmp_path):
    """In Chromium (no native application/vnd.apple.mpegurl, window.Hls.isSupported() === true), HLS live view
    uses hls.js after fetching the camera ticket and destroys the Hls instance on stop."""
    url, _ = printers_hub
    no_hls_text = T("printer_camera_no_hls")
    page = _drive(url, tmp_path, PRE + UNLOCK + """
const realFetch = window.fetch.bind(window);
const events = [];
const livePayload = {
  summary: { gcode_state: "IDLE", percent: 0 },
  state: "connected", family: "bambu", name: "Workshop X1",
  camera: { kind: "hls" }, controls: { light: true },
  status: { gcode_state: "IDLE", job: "", percent: 0, layer: 0, total_layers: 0,
    remaining_min: 0, temps: { nozzle: [{ current: 25, target: 0 }], bed: { current: 25, target: 0 } },
    ams: [], hms: [], print_error: "", light: "off", notes: [] }
};
window.fetch = async (u, init) => {
  const s = String(u), m = (init && init.method) || "GET";
  if (/\\/setup\\/api\\/printers\\/[^/]+\\/(live|usage|camera\\/ticket|camera\\/close)/.test(s)) {
    events.push(m + " " + s.replace(/^.*\\/setup\\/api\\//, ""));
    if (s.includes("/live")) return Response.json(livePayload);
    if (s.includes("/usage")) return Response.json({ entries: [] });
    if (s.includes("/camera/ticket")) return Response.json({ ticket: "t1", expires_in: 60 });
    if (s.includes("/camera/close")) return Response.json({ closed: true });
  }
  return realFetch(u, init);
};
const hlsLoaded = typeof window.Hls === "function";
const hlsSupported = hlsLoaded && window.Hls.isSupported();
const nativeHls = document.createElement("video").canPlayType("application/vnd.apple.mpegurl");
const hlsCalls = { opts: null, src: null, attachedToVideo: false, destroyed: 0, withCredentials: false };
const RealHls = window.Hls;
window.Hls = class extends RealHls {
  constructor(opts) {
    super(opts);
    hlsCalls.opts = { enableWorker: opts.enableWorker, lowLatencyMode: opts.lowLatencyMode };
    if (typeof opts.xhrSetup === "function") {
      const fakeXhr = { withCredentials: false };
      opts.xhrSetup(fakeXhr);
      hlsCalls.withCredentials = fakeXhr.withCredentials;
    }
  }
  loadSource(src) { events.push("hls.loadSource"); hlsCalls.src = src; }
  attachMedia(el) { events.push("hls.attachMedia"); hlsCalls.attachedToVideo = !!(el && el.tagName === "VIDEO"); }
  destroy() { events.push("hls.destroy"); hlsCalls.destroyed++; super.destroy(); }
};
location.hash = "#printers";
await until(() => rowOf("Workshop X1") && !S.printers_redacted, "the rows");
const x1 = rowOf("Workshop X1");
x1.querySelector(".coll__expand").click();
await until(() => { const b = x1.querySelector(".plive [data-action='camera']"); return b && !b.hidden; }, "camera button");
const plive = x1.querySelector(".plive");
$('[data-action="camera"]', plive).click();
await until(() => hlsCalls.src !== null && hlsCalls.attachedToVideo, "hls.js attached");
const camBox = $(".plive__cam", plive);
const videoMounted = !!camBox.querySelector("video.plive__video");
const noHlsShown = camBox.textContent.includes(""" + repr(no_hls_text) + """);
$('[data-action="camera"]', plive).click();
await until(() => hlsCalls.destroyed === 1 && events.includes("POST printers/00M00A000000001/camera/close"), "hls destroyed and session closed");
return { hlsLoaded, hlsSupported, nativeHls, hlsCalls, videoMounted, noHlsShown, events };
""")
    assert page["hlsLoaded"] is True, page
    assert page["hlsSupported"] is True, page
    assert page["nativeHls"] in ("", "maybe"), page
    assert page["videoMounted"] is True and page["noHlsShown"] is False, page
    assert page["hlsCalls"]["opts"] == {"enableWorker": False, "lowLatencyMode": False}, page
    assert page["hlsCalls"]["withCredentials"] is True, page
    assert page["hlsCalls"]["src"].endswith("/setup/api/printers/00M00A000000001/camera/index.m3u8?ticket=t1"), page
    assert page["hlsCalls"]["attachedToVideo"] is True and page["hlsCalls"]["destroyed"] == 1, page
    assert page["events"].index("POST printers/00M00A000000001/camera/ticket") < page["events"].index("hls.loadSource"), page


def test_select_second_core_one_l_from_discovery(monkeypatch, request, tmp_path):
    import httpx
    from spoolwarden.bridge import family, prusalink

    serials = {"192.168.1.21": "CORE001", "192.168.1.22": "CORE002"}

    def device(req):
        data = {"/api/version": {"printer": prusalink.MODEL_VERSION},
                "/api/v1/info": {"serial": serials[req.url.host]},
                "/api/v1/status": {"printer": {"state": "READY"}}}
        return httpx.Response(200, json=data[req.url.path])

    fleet = prusalink.PrusaFleet([prusalink.PrusaLink(host, "maker", "fixture", transport=httpx.MockTransport(device))
                                  for host in serials])
    real = api.create_app

    def with_fleet(*args, **kwargs):
        kwargs["printers"] = family.Printers(providers={"prusa": fleet})
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "create_app", with_fleet)
    url, _ = request.getfixturevalue("printers_hub")
    page = _drive(url, tmp_path, ADD_PRE + """
const region = await openAdd();
const scan = [...region.querySelectorAll("button")].find(b => text(b).endsWith("— prusa"));
scan.click();
const rows = await until(() => {
  const found = [...region.querySelectorAll(".printers-add__found li")].filter(li => text(li).includes("CORE00"));
  return found.length === 2 && found;
}, "two individually identified CORE One L printers");
const second = rows.find(li => text(li).includes("CORE002")).querySelector("button");
const label = second.getAttribute("aria-label");
second.click();
await until(() => !open() && rowOf("Prusa CORE One L"), "the selected printer");
return { label, posts };
""")
    assert "CORE002" in page["label"]
    assert page["posts"] == [["printers", {"family": "prusa", "candidate": "CORE002", "code": CODE}]]
    records = registry.load()
    assert records["CORE002"].host == "192.168.1.22"
    assert "CORE001" not in records

def test_printer_actions_schedule_and_reopen_completed_service(printers_hub, tmp_path):
    url, _ = printers_hub
    result = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
const row = await until(() => rowOf("Workshop X1"), "the configured printer");
const openCare = async () => {
  const trigger = rowOf("Workshop X1").querySelector('[aria-haspopup="menu"]');
  trigger.click();
  (await until(() => $('[data-action="printer-care"]'), "care menu")).click();
  return await until(() => [...document.querySelectorAll("dialog[open]")].find(d => d.textContent.includes("Service schedule")), "service console");
};
let dialog = await openCare();
const drawer = name => [...dialog.querySelectorAll("details")].find(e => text(e.querySelector("summary")) === name);
const change = (box, title, value) => {
  const f = [...box.querySelectorAll("label")].find(l => text(l).includes(title));
  const c = f.control || f.querySelector("input,select") || box.querySelector("#" + CSS.escape(f.htmlFor));
  c.value = value; c.dispatchEvent(new Event("change", {bubbles:true}));
};
const schedule = drawer("Service schedule");
schedule.open = true;
change(schedule, "Task", "Clean drive");
change(schedule, "Service interval", "10");
change(schedule, "Model guidance", "Service card for this model");
schedule.querySelector("button").click();
const completion = await until(() => drawer("Complete service"), "saved schedule");
completion.open = true;
change(completion, "Parts", "New drive gear");
change(completion, "Duration", "15");
completion.querySelector("button").click();
await until(() => [...dialog.querySelectorAll("li")].some(li => text(li).includes("New drive gear")), "saved service record");
dialog.querySelector('[data-action="confirm"]').click();
await until(() => !dialog.open, "closed service console");
dialog = await openCare();
return {history: [...dialog.querySelectorAll("li")].map(text)};
""")
    assert any("Clean drive" in row and "New drive gear" in row and "15 min" in row for row in result["history"])


def test_a_printers_row_names_the_model_not_the_code(printers_hub, monkeypatch, tmp_path):
    registry.upsert(registry.Printer("01P00A000000021", "Shop P1S", "C12", "192.0.2.51", "12345678", True))
    voron = next(p for p in registry.load().values() if p.family == "klipper" and p.configured)
    detect.save(detect.Detected("SOVOL-SV08-MAX", "single", True), klipper_manager._detected_path(voron.serial))
    monkeypatch.setattr(FakeManager, "klipper", klipper_manager.KlipperFamily(None), raising=False)      # never started: reads the detection
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
await until(() => rowOf("Shop P1S"), "the rows");
const sub = (name) => text($(".coll__sub", rowOf(name)));
return { p1s: sub("Shop P1S"), klipper: sub(""" + json.dumps(voron.name) + """) };
""", width=1400)
    assert page == {"p1s": "P1S", "klipper": "Sovol SV08 MAX"}


def test_a_slot_count_with_an_unknown_slot_stays_in_its_column(printers_hub, monkeypatch, tmp_path):
    held = FakeManager.status

    def status(self, serial):
        st = held(self, serial)
        if serial == X1:
            st["ams"][0]["slots"][3].update(present=None, spool=None, type="", color_hex="")
        return st

    monkeypatch.setattr(FakeManager, "status", status, raising=False)
    url, _ = printers_hub
    page = _drive(url, tmp_path, PRE + UNLOCK + """
location.hash = "#printers";
const count = await until(() => rowOf("Workshop X1") && $(".slot-strip__count", rowOf("Workshop X1")), "the count");
const cell = count.closest(".coll__cell"), range = document.createRange();
range.selectNodeContents(count);
return { text: text(count), over: Math.round(Math.max(...[...range.getClientRects()].map((r) => r.right)) - cell.getBoundingClientRect().right) };
""", width=1400)
    assert "not known" in page["text"] and page["over"] <= 0


# ================================================================================ the locked row's panel, and a nine-slot strip

PANEL = PRE + """
const panelOf = (name) => $("#detail-host[open] .detail") || document.getElementById(rowOf(name).querySelector(".coll__expand").getAttribute("aria-controls"));
const standIns = () => performance.getEntriesByType("resource").map((e) => e.name).filter((n) => /printers\\/locked-/.test(n));
const seen = (name) => { const p = panelOf(name).querySelector(".plive"); return { note: text(p.querySelector(".plive__locked")),
  unlock: !!p.querySelector(".plive__locked button"), all: p.innerText, errors: [...p.querySelectorAll(".result")].filter((e) => e.dataset.state === "bad").map(text) }; };
document.documentElement.setAttribute("data-look", "__LOOK__");
location.hash = "#printers";
await until(() => rowOf("Workshop X1") && rowOf("Garage Voron"), "the rows");
// a phone, a pane and a sheet hold one printer at a time
const names = SW.phone() || ["sheet", "pane"].includes(SW.profile().detail) ? ["__ONE__"] : ["Workshop X1", "Garage Voron"];
for (const name of names) rowOf(name).querySelector(".coll__expand").click();
await sleep(1500);
const out = { locked: SW.lock.state, before: names.map(seen), askedBefore: standIns() };
SW.setLock("unlocked", { code: "__CODE__" });
await until(() => names.every((n) => /Connected/.test(text(panelOf(n).querySelector(".plive__state")))), "the live values in the open panel");
out.after = names.map(seen);
SW.setLock("locked");
await sleep(12000);                                   // past the list's next read
out.again = names.map(seen);
out.sheet = !!$("#detail-host[open] .detail");
out.askedAfter = standIns();
return out;
"""


@pytest.mark.parametrize("width, one, look", [(1280, "Workshop X1", "console"), (390, "Workshop X1", "console"), (390, "Garage Voron", "console"),
                                              (1280, "Workshop X1", "palette"), (1280, "Garage Voron", "panes"), (1280, "Workshop X1", "workbench")])
def test_a_locked_rows_panel_asks_nothing_and_loads_after_the_unlock(printers_hub, monkeypatch, tmp_path, width, one, look):
    url, _ = printers_hub
    klipper = StubKlipper()
    klipper.status = lambda pid: _klipper_status()
    klipper.model = lambda pid: (SimpleNamespace(light_on="", key="generic", name=""),)
    monkeypatch.setattr(FakeManager, "klipper", klipper, raising=False)
    page = _drive(url, tmp_path, PANEL.replace("__ONE__", one).replace("__LOOK__", look), width)
    assert page["locked"] == "locked" and page["askedBefore"] == [] and page["askedAfter"] == [], page
    for got in page["before"]:
        assert got["unlock"] and T("live_locked") in got["note"] and got["errors"] == [], page
        assert T("printer_waiting") not in got["all"] and "no such printer" not in got["all"], page
    for got in page["after"]:
        assert got["errors"] == [] and T("printer_waiting") not in got["all"], page
    for got in page["again"]:
        assert got["unlock"] and got["errors"] == [], page


@pytest.fixture
def nine_slots(printers_hub, monkeypatch):
    """Workshop X1 as a dual-nozzle printer with two AMS units and an outside spool: nine slots, two of them not known."""
    trays = lambda filled: [{"id": str(i), "tray_type": "PLA" if i < filled else "", "tray_color": "47C1A8FF" if i < filled else "",
                             "tray_info_idx": "GFA00"} for i in range(4)]
    report = {**X1_REPORT, "nozzle_temper": 30, "ams": {"tray_now": "1", "ams": [{"id": "0", "tray": trays(4)}, {"id": "1", "tray": trays(2)}]}}
    held = bridge_status.summarize(report, [], printer_name="Workshop X1", model="H2D")
    slots = [s for unit in held["ams"] for s in unit["slots"]]
    held["ams"] = [{**held["ams"][0], "slots": slots + [{**slots[-1], "slot": 254, "label": "Ext", "present": None}]}]
    held["ams"][0]["slots"][-2] = {**slots[-1], "present": None}
    rest = FakeManager.status
    monkeypatch.setattr(FakeManager, "status", lambda self, serial: held if serial == X1 else rest(self, serial), raising=False)
    return printers_hub


@pytest.mark.parametrize("width", [1280, 1440, 1920, 390])
def test_nine_slots_and_their_line_stay_in_the_slots_column(nine_slots, tmp_path, width):
    url, _ = nine_slots
    page = _drive(url, tmp_path, PRE + """
location.hash = "#printers";
const strip = () => rowOf("Workshop X1") && rowOf("Workshop X1").querySelector(".slot-strip--compact");
await until(strip, "the strip");
await sleep(300);
const cell = strip().closest("[data-col=slots]"), box = cell.getBoundingClientRect();
const next = cell.parentElement.querySelector("[data-col=connection]").getBoundingClientRect();
const parts = [...strip().querySelectorAll(".swatch, .slot-strip__count")].map((e) => e.getBoundingClientRect());
return { swatches: strip().querySelectorAll(".swatch").length, line: text(strip().querySelector(".slot-strip__count")),
  out: parts.filter((r) => r.right > box.right + 0.5 || r.left < box.left - 0.5).length,
  over: parts.filter((r) => next.width && r.right > next.left + 0.5 && r.left < next.right && r.bottom > next.top && r.top < next.bottom).length,
  sideways: document.documentElement.scrollWidth - document.documentElement.clientWidth };
""", width)
    assert page["swatches"] == 9 and "9" in page["line"], page
    assert page["out"] == 0 and page["over"] == 0 and page["sideways"] <= 0, page


# The row menu of a locked row: the choice is made before the code is typed, so no address may be built before it
MENU = PRE + """
const standIns = () => performance.getEntriesByType("resource").map((e) => e.name).filter((n) => /printers\\/locked-/.test(n));
const sent = () => performance.getEntriesByType("resource").map((e) => e.name.replace(/^.*\\/setup\\/api\\//, "")).filter((n) => n.startsWith("printers/"));
const dialog = (has) => until(() => [...document.querySelectorAll("dialog[open]")].find(has), "a dialog");
const type = (input, value) => { input.value = value; input.dispatchEvent(new Event("input", { bubbles: true })); };
const buttonOf = (root, label) => [...root.querySelectorAll("button")].find((b) => text(b) === label);
async function choose(label) {
  rowOf("Workshop X1").querySelector('[data-col="actions"] .actions .btn--icon').click();
  (await until(() => [...document.querySelectorAll('[role="menuitem"]')].find((i) => i.getClientRects().length && text(i) === label), label)).click();
}
async function code() {
  const dlg = await dialog((d) => d.querySelector("input[name=code]"));
  type(dlg.querySelector("input[name=code]"), "__CODE__");
  (buttonOf(dlg, "__CONTINUE__") || buttonOf(dlg, "__UNLOCK__")).click();
}
location.hash = "#printers";
await until(() => rowOf("Workshop X1"), "the rows");
const out = { locked: SW.lock.state };
"""


def _menu(url, tmp_path, script):
    words = {"__CONTINUE__": T("unlock_continue"), "__UNLOCK__": T("unlock_button")}
    for key, value in words.items():
        script = script.replace(key, value)
    return _drive(url, tmp_path, script)


def test_care_from_a_locked_row_loads_and_saves_for_the_real_printer(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + f"""
await choose({T("care_title")!r});
await code();
const sheet = await dialog((d) => d.querySelector("details"));
const form = [...sheet.querySelectorAll("details")].find((d) => text(d.querySelector("summary")) === {T("care_schedule")!r});
form.open = true;
const fields = [...form.querySelectorAll("input, select")];
type(fields[0], "Grease the rods"); type(fields[2], "100"); type(fields[3], "By the guide");
buttonOf(form, {T("care_schedule")!r}).click();
await until(() => text(sheet).includes({T("care_saved")!r}), "the save: " + text(sheet).slice(0, 300));
out.saved = text(sheet).includes("Grease the rods");
out.standIns = standIns(); out.sent = sent();
return out;
""")
    assert page["locked"] == "locked" and page["standIns"] == [], page
    assert page["saved"] and any(n.startswith(f"printers/{X1}/care") for n in page["sent"]), page


def test_rename_and_saved_reports_from_a_locked_row_reach_the_real_printer(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + f"""
await choose({T("common_rename")!r});
await code();
const ask = await dialog((d) => d.querySelector("input[name=name]"));
type(ask.querySelector("input[name=name]"), "Studio X1");
buttonOf(ask, {T("common_rename")!r}).click();
await until(() => S.printers.list.some((x) => x.name === "Studio X1"), "the new name");
SW.setLock("locked");
await sleep(12000);                                   // past the list's next read: the rows are stand-ins again
rowOf("Studio X1").querySelector('[data-col="actions"] .actions .btn--icon').click();
(await until(() => [...document.querySelectorAll('[role="menuitem"]')].find((i) => i.getClientRects().length && text(i) === {T("printers_saved_reports")!r}), "reports")).click();
await code();                                         // the code is asked first, then the drawer opens
await until(() => sent().some((n) => n.endsWith("/reports")), "the reports read");
await sleep(300);
out.standIns = standIns(); out.sent = sent();
return out;
""")
    assert page["locked"] == "locked" and page["standIns"] == [], page
    assert f"printers/{X1}/rename" in page["sent"] and f"printers/{X1}/reports" in page["sent"], page


# What follows a choice on a locked row is shown in the row that is on screen after the redraw
NOTE = """
const noteOf = (name) => { const r = rowOf(name); return r ? text(r.querySelector(".coll__row--note .result[data-state]:not([data-state=run])")) : null; };
"""


@pytest.mark.parametrize("name, label, printer", [("Workshop X1", "printers_test", "x1"), ("Garage Voron", "printers_detect", "voron")])
def test_test_connection_and_detect_on_a_locked_row_ask_for_the_code_first(printers_hub, tmp_path, name, label, printer):
    url, voron = printers_hub
    press = ('rowOf("Workshop X1").querySelector(\'[data-col="actions"] .actions button\').click();' if printer == "x1"
             else f'rowOf("Garage Voron").querySelector(\'[data-col="actions"] .actions .btn--icon\').click();\n'
                  f'(await until(() => [...document.querySelectorAll(\'[role="menuitem"]\')].find((i) => i.getClientRects().length && text(i) === {T(label)!r}), "detect")).click();')
    page = _menu(url, tmp_path, MENU + NOTE + f"""
{press}
await code();
out.note = await until(() => noteOf({name!r}), "the result in the row on screen: " + JSON.stringify(sent()));
out.standIns = standIns(); out.sent = sent();
return out;
""")
    serial, what = (X1, "test") if printer == "x1" else (voron, "detect")
    assert page["locked"] == "locked" and page["standIns"] == [], page
    assert f"printers/{serial}/{what}" in page["sent"] and "no such printer" not in page["note"].lower(), page


def test_rename_from_a_locked_row_says_saved_in_the_new_row(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + NOTE + f"""
await choose({T("common_rename")!r});
await code();
const ask = await dialog((d) => d.querySelector("input[name=name]"));
type(ask.querySelector("input[name=name]"), "Studio X1");
buttonOf(ask, {T("common_rename")!r}).click();
out.note = await until(() => noteOf("Studio X1"), "the message in the renamed row");
return out;
""")
    assert page["note"].startswith("Saved."), page


# Round two: one way into every action of a locked row
ROW = """
const noteIn = (name) => { const r = rowOf(name); return r ? text(r.querySelector(".coll__row--note .result[data-state]")) : null; };
const notes = () => [...document.querySelectorAll(".printers-list .result[data-state]")].map(text);
const armed = { on: false };
"""


def test_map_slots_from_a_locked_row_shows_progress_and_stop_in_the_row(printers_hub, mapper, monkeypatch, tmp_path):
    monkeypatch.setattr(mapper, "start", lambda *a, **k: setattr(mapper, "state", "running"), raising=False)
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + ROW + f"""
await choose({T("printers_map_slots")!r});
await code();
const ask = await dialog((d) => buttonOf(d, {T("printers_map_slots")!r}));
buttonOf(ask, {T("printers_map_slots")!r}).click();
out.note = await until(() => {{ const r = rowOf("Workshop X1"); const b = r && buttonOf(r.querySelector(".coll__row--note"), {T("common_stop")!r}); return b && b.getClientRects().length ? noteIn("Workshop X1") || "stop" : null; }}, "progress and Stop in the row: " + JSON.stringify([sent(), notes()]));
out.standIns = standIns();
return out;
""")
    assert page["standIns"] == [] and page["note"], page


def test_lane_data_on_a_locked_row_is_a_value_and_not_a_choice(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + f"""
rowOf("Garage Voron").querySelector(".coll__expand").click();
await sleep(500);
const region = document.getElementById(rowOf("Garage Voron").querySelector(".coll__expand").getAttribute("aria-controls"));
out.choices = region.querySelectorAll(".printers-lane input, .printers-lane button").length;
out.shown = [...region.querySelectorAll(".kv__row")].filter((r) => text(r).startsWith({T("printers_fact_lane_data")!r})).map((r) => text(r.querySelector(".kv__value")));
return out;
""")
    assert page["locked"] == "locked" and page["choices"] == 0 and page["shown"] == [T("printers_lane_auto")], page


def test_a_new_address_typed_from_a_locked_row_is_said_in_that_printers_row_only(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + ROW + f"""
const prev = window.fetch;
window.fetch = (input, init) => String(typeof input === "string" ? input : input.url).endsWith("/address")
  ? Promise.resolve(Response.json({{ ok: true }})) : prev(input, init);        // no printer is there to answer
await choose({T("printers_change_address")!r});
await code();
const ask = await dialog((d) => d.querySelector("input[name=address]"));
type(ask.querySelector("input[name=address]"), "192.0.2.77");
type(ask.querySelector("input[name=access_code]"), "12345678");
buttonOf(ask, {T("printers_change_address")!r}).click();
out.note = await until(() => noteIn("Workshop X1"), "the message in the row: " + JSON.stringify(notes()));
SW.setLock("locked");
await sleep(12000);
out.after = notes();
return out;
""")
    assert "192.0.2.77" in page["note"] and not any("192.0.2.77" in n for n in page["after"]), page


def test_test_in_a_locked_sheet_answers_in_the_open_sheet(printers_hub, tmp_path):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU.replace("location.hash", 'document.documentElement.setAttribute("data-look", "palette");\nlocation.hash', 1) + f"""
const sheet = () => document.querySelector("#detail-host[open] .detail");
rowOf("Workshop X1").querySelector(".coll__expand").click();
await until(sheet, "the sheet");
sheet().querySelector('[data-action="test-connection"]').click();
await code();
out.note = await until(() => sheet() && text(sheet().querySelector(".result[data-state]:not([data-state=run]):not(.plive__msg)")), "the result in the open sheet");
out.standIns = standIns();
out.details = document.querySelectorAll("#detail-host .detail").length;
return out;
""")
    assert page["standIns"] == [] and page["details"] == 1 and "192.0.2.40" in page["note"], page


@pytest.mark.parametrize("how", ["fails", "gone"])
def test_a_locked_rows_action_says_so_when_the_printer_cannot_be_read(printers_hub, tmp_path, how):
    url, _ = printers_hub
    page = _menu(url, tmp_path, MENU + ROW + f"""
const prev = window.fetch;
window.fetch = async (input, init) => {{
  const res = await prev(input, init);
  if (!armed.on || !String(typeof input === "string" ? input : input.url).endsWith("/setup/api/state")) return res;
  if ("{how}" === "fails") return new Response(JSON.stringify({{ error: "boom" }}), {{ status: 500, headers: {{ "Content-Type": "application/json" }} }});
  const body = await res.json();
  body.printers.list = body.printers.list.filter((p) => p.name !== "Workshop X1");
  return Response.json(body);
}};
armed.on = true;
rowOf("Workshop X1").querySelector('[data-col="actions"] .actions button').click();
await code();
out.note = await until(() => notes().find((n) => n.includes("Workshop X1")), "one sentence at the top: " + JSON.stringify(notes()));
out.sent = sent().filter((n) => n.endsWith("/test"));
return out;
""")
    assert page["note"].startswith(T("printers_row_unread", name="Workshop X1")) and page["sent"] == [], page


def test_every_row_menu_entry_of_a_locked_row_reaches_only_its_own_printer(printers_hub, tmp_path):
    url, voron = printers_hub
    rows = {"Workshop X1": (X1, ["care_title", "printers_map_slots", "printers_map_loading", "common_rename", "printers_change_address",
                                 "printers_replace_access_code", "printers_collect_report", "printers_saved_reports", "printers_forget"]),
            "Garage Voron": (voron, ["care_title", "printers_detect", "printers_map_loading", "common_rename", "printers_change_address",
                                     "printers_set_key", "printers_forget"])}
    for name, (serial, entries) in rows.items():
        for entry in entries:
            page = _menu(url, tmp_path, MENU + f"""
rowOf({name!r}).querySelector('[data-col="actions"] .actions .btn--icon').click();
const items = await until(() => {{ const i = [...document.querySelectorAll('[role="menuitem"]')].filter((x) => x.getClientRects().length); return i.length ? i : null; }}, "the menu");
out.menu = items.map(text);
items.find((i) => text(i) === {T(entry)!r}).click();
await code();
await until(() => sent().some((n) => n !== "printers/states") || document.querySelector("dialog[open]:not(:has(input[name=code]))"), "what the entry does");
await sleep(400);
out.standIns = standIns(); out.sent = sent().filter((n) => n !== "printers/states");
return out;
""")
            assert page["menu"] == [T(e) for e in entries], (name, page)
            assert page["standIns"] == [] and all(n.startswith(f"printers/{serial}/") for n in page["sent"]), (name, entry, page)
