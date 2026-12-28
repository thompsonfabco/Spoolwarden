"""AUT-5 on the web app (step S3.4, the design, accessibility): the page audit (tests/page_audit.js) in every view, Console
light and dark, at 1280 px and 320 px, through tests/aut5_run.mjs in a headless Chrome, Edge or Chromium already on
the machine. Example data only (the example-data rules: "Workshop hub", invented filaments).

Findings of today's markup that a later step rebuilds are listed in tests/allowlists/aut5/; a line nothing matches
fails the run. Skipped when Node 22+ or a Chromium-family browser is missing (the runner exits 2 for "no browser")."""
from __future__ import annotations

import calendar
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from fakes import serving
from spoolwarden import config, intake_history, inventory, modules, pairing
from spoolwarden.api import create_app
from spoolwarden.bridge import registry, status as bridge_status
from spoolwarden.profiles import lines
from spoolwarden.spoolman import Spoolman
from spoolwarden.web import mcp_tools
from spoolwarden.web.intake import IntakeApp
from test_hub_presets_ui import _drive as _page_drive
from test_web_printers import SERIAL, FakeKit

pytestmark = pytest.mark.browser_audit      # tools/testenv runs the browser audits as a group of 2 workers

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "tests" / "aut5_run.mjs"
ALLOW = ROOT / "tests" / "allowlists" / "aut5"      # a folder, one file per screen
VIEWS = "#add,#spools,#printers,#recent,#recent,#presets,#settings"     # the Hub tests drive these: PAGES, with the record page as a second #recent (they know no record id; the allow-list counts are for seven views)
PAGES = ("#add", "#spools", "#printers", "#recent", "#recent/{id}", "#presets", "#settings")     # {id}: the seeded record
ALLOW_PRINTERS = ROOT / "tests" / "aut5_allowlist_printers.txt"      # the same list for the run with Printers on (S3.11)
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}
FILAMENTS = [("Polymaker", "PolyTerra PLA Charcoal Black", "PLA", "2B2B2E"),
             ("Bambu Lab", "PETG HF Orange", "PETG", "F2762E"),
             ("eSUN", "ABS+ White", "ABS", "F4F4F2"),
             ("Prusament", "PLA Galaxy Silver", "PLA", "8D9199")]


class PrintersKit(FakeKit):
    """The fake kit of test_web_printers with a fuller printers page: four slots (one empty, one in use), a Klipper printer, a
    found Bambu Lab printer, and filament used with the spool it was taken from (example data only)."""

    def __init__(self):
        super().__init__()
        slots = [{"slot": i, "label": f"A{i + 1}", "say": [], "type": "PLA", "color_hex": hx, "active": i == 0, "present": True, "reading": False,
                  "spool": {"id": 7 + i, "name": name, "material": "PLA", "color_hex": hx, "remaining_weight": 612.0 - 100 * i}}
                 for i, (hx, name) in enumerate([("2B2B2E", "Polymaker PolyTerra PLA Charcoal Black"), ("F2762E", "Bambu Lab PETG HF Orange"),
                                                  ("8D9199", "Prusament PLA Galaxy Silver")])]
        slots.append({"slot": 3, "label": "A4", "say": [], "type": "", "color_hex": "", "active": False, "present": False, "reading": False, "spool": None})
        self.status["ams"][0]["slots"] = slots
        self.status["hms"] = [{"code": "0300_0100", "text": "The chamber door is open."}]

    def get(self, path):
        if path == "/api/printers":
            self.calls.append(("GET", path))
            return {"printers": [
                {"id": SERIAL, "name": "Workshop X1", "model": "BL-P001", "model_name": "X1 Carbon", "family": "bambu", "ip": "192.0.2.40", "configured": True,
                 "state": "connected", "camera": {"kind": "mjpeg"}, "pinned": True},
                {"id": "garage-voron", "name": "Garage Voron", "family": "klipper", "host": "192.0.2.57", "configured": True, "state": "connected"},
                {"id": "03W00X123456789", "name": "Study A1", "model_name": "A1 mini", "family": "bambu", "ip": "192.0.2.58", "configured": True, "state": "offline"},
                {"id": "0948ZZ0A0000099", "name": "P1S", "model_name": "P1S", "family": "bambu", "ip": "192.0.2.42", "configured": False, "state": "not_configured"}]}
        if path.startswith(f"/api/printers/{SERIAL}/usage"):
            return {"entries": [{"id": "u1", "at": "2026-11-12T14:05:00", "job": "Benchy", "slot": "A1", "grams": 12.4, "undone": False,
                                 "spool": {"id": 7, "vendor": "Polymaker", "name": "PolyTerra PLA Charcoal Black", "material": "PLA", "colour": "2B2B2E", "state": "opened"}},
                                {"id": "u0", "at": "2026-11-10T09:30:00", "job": "Test cube", "slot": "A2", "grams": 5.0, "undone": True, "spool": None}]}
        return super().get(path)


class WaitingKit(PrintersKit):
    """PrintersKit with an assignment waiting on two slots: the empty A4 (the case of the spool put there before it is loaded) and the loaded A2."""

    def __init__(self):
        super().__init__()
        slots = self.status["ams"][0]["slots"]
        slots[1]["pending"] = {"spool_id": 12, "text": "Waiting for A2 to load"}
        slots[3]["pending"] = {"spool_id": 13, "text": "Waiting for the filament in A4"}


class ChangingKit(PrintersKit):
    """PrintersKit that keeps its printer list: an add makes a printer (still connecting, so its page says Added.), a forget removes it."""

    def __init__(self):
        super().__init__()
        self.listed = None

    def get(self, path):
        out = super().get(path)
        if path == "/api/printers":
            if self.listed is None:
                self.listed = out["printers"]
            return {"printers": [dict(p) for p in self.listed]}
        return out

    def post(self, path, body):
        if path == "/api/printers":
            self.get(path)
            if body.get("family") == "klipper":
                new = {"id": "bench-voron", "name": body.get("name") or "Bench Voron", "family": "klipper", "host": body["host"], "configured": True, "state": "connecting"}
                self.listed.append(new)
            else:
                new = next(p for p in self.listed if p["id"] == body["serial"])
                new.update(configured=True, state="connecting", name=body.get("name") or new["name"])
            return {"printer": dict(new)}
        return super().post(path, body)

    def delete(self, path):
        self.get("/api/printers")
        gone = path.rsplit("/", 1)[-1]
        self.listed = [p for p in self.listed if p["id"] != gone]
        return {"ok": True, "id": gone}


class ListenerKit(ChangingKit):
    """ChangingKit whose Klipper add answers as a base Hub does for a paired device: the printer is in, the listener is not
    changed, and the answer names the console's Klipper screen."""

    def post(self, path, body):
        out = super().post(path, body)
        if path == "/api/printers" and body.get("family") == "klipper":
            out.update(listener=LISTENER_NOTE, console_path="#inventory/klipper")
        return out


LISTENER_NOTE = "The Klipper compatibility listener has not followed this change: open the Hub console, Klipper screen, or run: sudo spoolwarden klipper-compat --follow"   # the note the Hub shows when the Klipper listener did not follow a change


class GuidedKit(ChangingKit):
    """ChangingKit that also answers the guided add's search and test (a found Klipper printer; a test that fails) and Clear slot (EV6b)."""

    def post(self, path, body):
        if path == "/api/printers/scan":
            return {"found": [{"id": "shelf-voron", "host": "192.0.2.90", "port": 7125, "name": "Shelf Voron", "configured": False}]}
        if path == "/api/printers/test":
            return {"reachable": False}                 # the kit route's answer
        if path.endswith("/clear"):
            return {"slot": path.split("/")[-2], "spool": {"id": 7, "vendor": "Polymaker", "name": "PolyTerra PLA Charcoal Black"}, "moved_back": "Rack 1",
                    "waiting_ended": True, "printer_cleared": False, "dry_run": body["dry_run"],
                    "text": "The printer still shows the old filament for this slot until a spool is loaded."}      # a Bambu Lab printer: the Hub's own sentence
        return super().post(path, body)


# The Slicer presets screen in the states the design, web app draws: filaments waiting for a line (nothing in lines.json), waiting with a
# line of their brand to join (the "Add to the line" select), every filament covered (the empty state), and switched off.
STATES = ("waiting", "waiting-with-a-line", "all-covered", "presets-off", "public-address")

# Recently added: a record added from two photos, edited by hand twice with the second edit undone (a revision, and
# one struck through), and one added at the Weigh Station with no photo; a seeded record also shows on the public address,
# where the page shows the notice instead
JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffdb004300ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
                     "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffc2000b080001000101011100ffc4001400010000"
                     "0000000000000000000000000000ffda0008010100013f10ffd9")
ITEM = {"vendor": "Polymaker", "name": "PolyTerra PLA Charcoal Black", "material": "PLA", "color_hex": "2B2B2E", "net": 1000,
        "tare": 140, "density": 1.31, "count": 2, "nozzle": 220, "bed": 55, "sealed": True, "line": "PolyTerra PLA"}


def _history(sm) -> str:
    intake_history.stash_read("r1", [JPEG, JPEG], {"items": [ITEM]}, "", None)
    made = inventory.add_and_link(sm, [dict(ITEM)], RULES, False, None)
    hid = intake_history.record_save(made.saved, source="phone", read_id="r1")
    intake_history.apply(sm, hid, item=0, values={"tare": 150})
    intake_history.apply(sm, hid, item=0, values={"nozzle": 215})
    intake_history.undo(sm, hid, 2)
    hand = {**ITEM, "vendor": "Bambu Lab", "name": "PETG HF Orange", "material": "PETG", "color_hex": "F2762E", "count": 1}
    intake_history.record_save(inventory.add_and_link(sm, [hand], RULES, False, None).saved, source="station")
    return hid


def _serving(param, tmp_path, monkeypatch, spoolman_url, history):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    mods = {n: False for n in modules.MODES["server"]}
    mods.update(web=True, ai_intake=True, presets=param != "presets-off")
    config.save({"placement": RULES, "modules": mods, "server_name": "Workshop hub", "web": {"lan": ["127.0.0.0/8"]}})
    api = spoolman_url + "/api/v1"
    made = []
    with httpx.Client() as c:
        vendors = {}
        for i, (vendor, name, material, colour) in enumerate(FILAMENTS):
            if vendor not in vendors:
                vendors[vendor] = c.post(api + "/vendor", json={"name": vendor, "empty_spool_weight": 200}).json()["id"]
            f = c.post(api + "/filament", json={"vendor_id": vendors[vendor], "name": name, "material": material,
                                                "color_hex": colour, "density": 1.24, "diameter": 1.75, "weight": 1000,
                                                "spool_weight": 200}).json()
            made.append((vendor, name, material, f["id"]))
            c.post(api + "/spool", json={"filament_id": f["id"], "location": "Rack 1" if i % 2 else "Sealed stock",
                                         "remaining_weight": 1000 - 150 * i})
    if param in ("waiting-with-a-line", "all-covered"):
        used: set[str] = set()
        ls = {}
        for vendor, name, material, fid in made:
            if param == "waiting-with-a-line" and vendor != "Prusament":
                continue
            product = name.rsplit(" ", 1)[0]
            line_id = lines.line_id_for(vendor, product)
            made_id = lines.new_filament_id(used)
            used.add(made_id)
            ls[line_id] = lines.Line(line_id=line_id, vendor=vendor, product=product, material=material, bambu_parent=None,
                                     parent_source="none", filament_id=made_id, created="2026-01-01T00:00:00Z",
                                     filaments=[fid] if param == "all-covered" else [])
        lines.save(ls)
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    hid = (history(sm) if callable(history) else _history(sm)) if history else None
    if param == "public-address":       # the web unit's page: its address has a path, and it keeps no history
        site = IntakeApp(mcp_tools.Tools(sm), public_url="https://hub.example.test/f", lan_cidrs=["127.0.0.0/8"], push=False)
        app, path = Starlette(routes=[Mount("/f", routes=site.routes())]), "/f/intake"
    else:
        app, path = Starlette(routes=IntakeApp(mcp_tools.Tools(sm), public_url=None, lan_cidrs=["127.0.0.0/8"], push=False).routes()), "/intake"
    running = serving.start(app)
    try:
        # on the public address a record address shows the same notice as the list, so its page title is the list's: the
        # audit asks for #recent a second time there, to keep every state at the same number of passes
        views = [v.replace("{id}", hid or "") if "{id}" in v and path == "/intake" else "#recent" if "{id}" in v else v for v in PAGES]
        yield SimpleNamespace(url=running.url + path, views=",".join(views), hid=hid)
    finally:
        running.stop()


@pytest.fixture(params=STATES[:4])
def served(request, tmp_path, monkeypatch, spoolman_url):
    """The web app's address as a string, in the four states of the presets screen: what the Hub tests import and drive."""
    for running in _serving(request.param, tmp_path, monkeypatch, spoolman_url, False):
        yield running.url


@pytest.fixture(params=STATES)
def served_web(request, tmp_path, monkeypatch, spoolman_url):
    """The web app with records in Recently added, in every state (and on the web unit's public address): .url, .views, .hid."""
    yield from _serving(request.param, tmp_path, monkeypatch, spoolman_url, True)


def _serve_printers(tmp_path, monkeypatch, spoolman_url, kit):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    mods = {n: False for n in modules.MODES["server"]}
    mods.update(web=True, ai_intake=True, presets=True, printers=True)
    config.save({"placement": RULES, "modules": mods, "server_name": "Workshop hub", "web": {"lan": ["127.0.0.0/8"]}})
    api = spoolman_url + "/api/v1"
    with httpx.Client() as c:
        vendors = {}
        for i, (vendor, name, material, colour) in enumerate(FILAMENTS):
            if vendor not in vendors:
                vendors[vendor] = c.post(api + "/vendor", json={"name": vendor}).json()["id"]
            f = c.post(api + "/filament", json={"vendor_id": vendors[vendor], "name": name, "material": material,
                                                "color_hex": colour, "density": 1.24, "diameter": 1.75, "weight": 1000,
                                                "spool_weight": 200}).json()
            c.post(api + "/spool", json={"filament_id": f["id"], "location": "Rack 1" if i % 2 else "Sealed stock",
                                         "remaining_weight": 1000 - 150 * i})
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    return serving.start(Starlette(routes=IntakeApp(mcp_tools.Tools(sm), public_url=None, lan_cidrs=["127.0.0.0/8"], push=False,
                                                    kit_api=kit()).routes()))


@pytest.fixture
def served_printers(tmp_path, monkeypatch, spoolman_url, request):
    """The same state with the Printers module on, over a fake kit (no printer, no kit server)."""
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, getattr(request, "param", PrintersKit))      # indirect: another kit
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.fixture
def served_waiting(tmp_path, monkeypatch, spoolman_url):
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, WaitingKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.fixture
def served_changing(tmp_path, monkeypatch, spoolman_url):
    """The Printers module over a kit that keeps what is added and forgotten."""
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, ChangingKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


class HttpsOrigin:
    """The web app answers a change only from its own https address, and this test's server is plain http: the Origin the browser
    sends is written as https here (shipped code is untouched), so Preview and Add can run in the page."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope["headers"] = [(k, b"https://" + v[len(b"http://"):] if k == b"origin" and v.startswith(b"http://") else v)
                                for k, v in scope["headers"]]
        await self.app(scope, receive, send)


def _serving_add(tmp_path, monkeypatch, spoolman_url, ai):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    mods = {n: False for n in modules.MODES["server"]}
    mods.update(web=True, ai_intake=ai, presets=True)
    config.save({"placement": RULES, "modules": mods, "server_name": "Workshop hub", "web": {"lan": ["127.0.0.0/8"]}})
    api = spoolman_url + "/api/v1"
    with httpx.Client() as c:
        vendors = {}
        for i, (vendor, name, material, colour) in enumerate(FILAMENTS):
            if vendor not in vendors:
                vendors[vendor] = c.post(api + "/vendor", json={"name": vendor, "empty_spool_weight": 200}).json()["id"]
            f = c.post(api + "/filament", json={"vendor_id": vendors[vendor], "name": name, "material": material,
                                                "color_hex": colour, "density": 1.24, "diameter": 1.75, "weight": 1000,
                                                "spool_weight": 200}).json()
            c.post(api + "/spool", json={"filament_id": f["id"], "location": "Rack 1" if i % 2 else "Sealed stock",
                                         "remaining_weight": 1000 - 150 * i})
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    app = Starlette(routes=IntakeApp(mcp_tools.Tools(sm), public_url=None, lan_cidrs=["127.0.0.0/8"], push=False).routes())
    running = serving.start(HttpsOrigin(app))
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.fixture
def served_add(tmp_path, monkeypatch, spoolman_url):
    yield from _serving_add(tmp_path, monkeypatch, spoolman_url, True)


@pytest.fixture
def served_off(tmp_path, monkeypatch, spoolman_url):
    """The same Hub with the Label Reader switched off."""
    yield from _serving_add(tmp_path, monkeypatch, spoolman_url, False)


def _node() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    major = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[0]
    return node if major.isdigit() and int(major) >= 22 else None


def _missing(why: str):
    """No Node 22 or no browser: a skip, or a failure where the run is required (AUT5_REQUIRED=1, e.g. in CI)."""
    if os.environ.get("AUT5_REQUIRED") == "1":
        pytest.fail(f"AUT5_REQUIRED=1 but {why}")
    pytest.skip(why)


def _run(*args: str) -> subprocess.CompletedProcess:
    node = _node()
    if not node:
        _missing("AUT-5 needs Node 22 or later")
    run = subprocess.run([node, str(RUNNER), *args], capture_output=True, encoding="utf-8", timeout=600)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("AUT-5 needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:          # a browser was found but cannot run headless on this machine (its error is shown)
        _missing("AUT-5: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    return run


def test_the_page_audit_passes_on_every_view(served_web):
    run = _run("--url", served_web.url, "--views", served_web.views, "--allow", str(ALLOW))
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["views"] == len(PAGES) * 2 * 2 and out["failing"] == 0      # seven views, two widths, light and dark



def _record_open_failures(run) -> list:
    """The findings that say the record did not open. A run that crashed (a code other than 0 or 1, or no report
    on stdout) or did not audit its two views (one view, two widths) is a failure, not an empty list."""
    assert run.returncode in (0, 1), run.stdout + run.stderr
    assert run.stdout.strip(), "the audit printed no report: " + run.stderr
    out = json.loads(run.stdout)
    assert out.get("views") == 2, out
    return [f for r in out.get("report", []) for f in r["findings"] if f["check"] in ("view did not show its content", "page error")]


def test_the_record_check_rejects_a_crashed_or_empty_run():
    """The check read empty output as {} and never looked at the exit code, so a crashed audit passed."""
    crashed = subprocess.CompletedProcess([], 1, stdout="", stderr="TypeError: boom")
    with pytest.raises(AssertionError):
        _record_open_failures(crashed)
    killed = subprocess.CompletedProcess([], 137, stdout="", stderr="")
    with pytest.raises(AssertionError):
        _record_open_failures(killed)
    half = subprocess.CompletedProcess([], 0, stdout=json.dumps({"views": 1, "failing": 0, "report": []}), stderr="")
    with pytest.raises(AssertionError):
        _record_open_failures(half)
    clean = subprocess.CompletedProcess([], 0, stdout=json.dumps({"views": 2, "failing": 0, "report": []}), stderr="")
    assert _record_open_failures(clean) == []
    broken = {"view": "#recent/x", "findings": [{"check": "page error"}]}
    found = subprocess.CompletedProcess([], 1, stdout=json.dumps({"views": 2, "failing": 1, "report": [broken]}), stderr="")
    assert _record_open_failures(found) == broken["findings"]


@pytest.mark.parametrize("look", ("console", "palette", "workbench", "panes"))
def test_a_record_opens_with_its_fields_in_every_theme(served_web, request, look):
    """Palette (a sheet), Workbench (a card) and Panes show the record in a dialog or a pane; it must open there with
    the 13 fields of its one saved item, as in Console where it opens in place, and without a page error."""
    if request.node.callspec.params["served_web"] != "waiting":
        pytest.skip("one data state is enough: the themes differ in markup, not in data")
    view = "#recent/" + served_web.hid
    run = _run("--url", served_web.url, "--views", view, "--widths", "375,1280", "--schemes", "light", "--look", look,
               "--count", f"{view}|.kv__row|13", "--allow", str(ALLOW))
    bad = _record_open_failures(run)
    assert not bad, bad


def test_the_page_audit_passes_on_the_printers_list_and_one_printer(served_printers):
    """S3.11: `#printers` (cards, the found printer) and `#printers/<id>` (status, slots, filament used, mapping, settings), live over the fake kit."""
    run = _run("--url", served_printers, "--views", f"#printers,#printers/{SERIAL}", "--allow", str(ALLOW_PRINTERS), "--settle", "1500")
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["views"] == 2 * 2 * 2 and out["failing"] == 0      # two views, two widths, light and dark


@pytest.fixture
def served_listener(tmp_path, monkeypatch, spoolman_url):
    """The Printers module over a kit that answers a Klipper add with the listener's hand-off."""
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, ListenerKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.fixture
def served_guided(tmp_path, monkeypatch, spoolman_url):
    """The Printers module over a kit that finds a Klipper printer, fails its test, and answers Clear slot."""
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, GuidedKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


FLOWS = ROOT / "tests" / "printers_flow_run.mjs"


def _flow(url: str, flow: str, width: int) -> dict:
    """One flow of the Printers screen in the browser (tests/printers_flow_run.mjs): the address it ends on, what it shows, the page's errors."""
    node = _node()
    if not node:
        _missing("the flow needs Node 22 or later")
    run = subprocess.run([node, str(FLOWS), "--url", url, "--flow", flow, "--width", str(width)], capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("the flow needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing("flow: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["errors"] == [] and not out["sideways"], json.dumps(out)
    return out


@pytest.mark.parametrize("flow, width", [("add-found", 375), ("add-klipper", 375), ("add-found", 768), ("add-klipper", 768)])
def test_a_printer_just_added_opens_with_added(served_changing, flow, width):
    """The add sheet's own Back lands before the address changes, so the page ends on the new printer (not back on #printers)."""
    out = _flow(served_changing, flow, width)
    assert out["opened"] and out["cardsAfter"] == out["cardsBefore"] + 1, json.dumps(out)
    assert out["hash"].startswith("#printers/") and out["events"][-1] == "hashchange:" + out["hash"], json.dumps(out)
    assert out["added"] and out["title"].startswith(out["h1"] if width <= 600 else "P1S" if flow == "add-found" else "Bench Voron"), json.dumps(out)


def test_a_klipper_add_that_the_hub_could_not_follow_says_so_in_a_toast(served_listener):
    """The base Hub's answer (the listener unchanged, the console's Klipper screen named) reaches the person as the Hub's own sentence."""
    out = _flow(served_listener, "add-klipper", 375)
    assert any(LISTENER_NOTE in t and t.startswith("Klipper compatibility: ") for t in out["toasts"]), json.dumps(out)


@pytest.mark.parametrize("width", [375, 768])
def test_forgetting_a_printer_closes_its_page(served_changing, width):
    """At tablet width the open printer can sit at #printers with no id, so no hashchange closes it after Forget."""
    out = _flow(served_changing, "forget", width)
    assert out["openBefore"] and not out["openAfter"] and not out["has404"], json.dumps(out)
    assert out["hash"] == "#printers" and "Workshop X1" not in out["cardsAfter"] and len(out["cardsAfter"]) == 2, json.dumps(out)
    if width > 600:
        assert out["hashBefore"] == "#printers", out        # the case that has no hashchange to rely on


@pytest.mark.parametrize("width", [375, 768])
def test_a_slot_with_a_waiting_assignment_says_so_in_its_row(served_waiting, width):
    """15b: the slot's `pending` text is shown in the new slot row, on the loaded slot and on the empty one; the others show nothing of it."""
    rows = {r["label"]: r for r in _flow(served_waiting, "waiting", width)["rows"]}
    assert rows["A2"]["waiting"] == ["Waiting for A2 to load"] and rows["A2"]["name"] == "Bambu Lab PETG HF Orange", rows
    assert rows["A4"]["waiting"] == ["Waiting for the filament in A4"] and rows["A4"]["name"] == "Empty", rows
    assert rows["A1"]["waiting"] == [] and rows["A3"]["waiting"] == [], rows


def test_an_address_for_no_printer_does_not_put_its_id_in_the_heading_or_title(served_printers):
    out = _flow(served_printers, "unknown", 375)
    assert "NOPE123" not in out["h1"] + out["title"] and "No such printer" in out["h1"], json.dumps(out)


@pytest.mark.parametrize("allow", [ALLOW, ALLOW_PRINTERS], ids=lambda p: p.name)
def test_the_allow_list_names_a_later_step_and_a_count_on_every_line(allow):
    text = "".join(f.read_text(encoding="utf-8") for f in sorted(allow.glob("*.txt"))) if allow.is_dir() else allow.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            check, where, count, reason = (x.strip() for x in line.split("|"))
            assert check and where and count.isdigit() and int(count) > 0 and "rebuilt by S3." in reason, line


# ---- Add spools (step S3.8): every state of the design, web app, driven in the page and audited -------------------------------------
# The Label Reader is not run here: the page's fetch answers `read` with a made-up reading (a small stand-in the state's
# script puts in), everything else (find, vendors, preview, add) is the real Hub on a fake Spoolman. A state script throws
# when the page is not in the state it names, then the runner audits that state at 1280 px and 320 px, light and dark.

READING = {"read_id": "r-1", "reader": "cloud", "tier": None, "confidence": None, "unsure": False, "confidence_rated": True,
           "engine": {"reader": "cloud", "model": "model-name", "tier": None},
           "confidence_summary": {"level": "low", "low": ["tare"], "medium": ["color_hex", "density"], "not_on_label": ["price_per_kg"]},
           "usage": {"model": "model-name", "input_tokens": 1800, "cached": 1200, "output_tokens": 240},
           "questions": ["Are the two orange spools the same lot?"], "note": "",
           "tag": {"nfc_id": "04:77:90:E", "age_seconds": 40, "reader": "station"}, "scale": {"grams": 1212, "age_seconds": 8},
           "items": [
               {"vendor": "Polymaker", "name": "PolyTerra PLA Charcoal Black", "material": "PLA", "net": 1000, "tare": 200, "density": 1.24,
                "count": 1, "color_hex": "2B2B2E", "color_name": "Charcoal", "color_family": "black", "sealed": False, "gross": 1212, "photos": [0], "estimates": ["density"],
                "price_line": "Price: $19.99/kg - order of 2026-10-02", "price_per_kg": 19.99, "existing_filament_id": None,
                "confidence_levels": {"vendor": "high", "name": "high", "material": "high", "color_hex": "medium", "net": "high",
                                      "tare": "high", "density": "medium", "nozzle": "high", "bed": "high", "price_per_kg": "high"}},
               {"vendor": "Bambu Lab", "name": "PETG HF Orange", "material": "PETG", "net": 1000, "tare": 250, "density": 1.27,
                "count": 2, "color_hex": "F2762E", "sealed": True, "sealed_reason": "The bag is closed.", "photos": [1], "estimates": ["tare"],
                "price_line": "", "existing_filament_id": None,
                "confidence_levels": {"vendor": "high", "name": "high", "material": "high", "color_hex": "high", "net": "high",
                                      "tare": "low", "density": "high", "nozzle": "high", "bed": "high", "price_per_kg": "not_on_label"}}]}
UNRATED = {**READING, "confidence_rated": False, "confidence_summary": {"level": "not_rated", "low": [], "medium": ["tare"], "not_on_label": []},
           "tag": None, "scale": None, "questions": [],
           "items": [{**i, "confidence_levels": {k: (None if v in ("high", "low") else v) for k, v in i["confidence_levels"].items()}} for i in READING["items"]]}

PRELUDE = r"""
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (what, fn, ms = 10000) => { const t0 = Date.now(); for (;;) { const v = fn(); if (v) return v; if (Date.now() - t0 > ms) throw new Error('Add spools: ' + what); await sleep(50); } };
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const text = (s) => ($(s) ? $(s).textContent.replace(/\s+/g, ' ').trim() : '');
const need = (what, ok) => { if (!ok) throw new Error('Add spools: ' + what); };
const typeIn = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); };
const reply = (body, status = 200) => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
const stub = (path, answer) => { const real = window.fetch.bind(window); window.fetch = (u, i) => (String(u).includes('/api/' + path) ? answer(u, i) : real(u, i)); };
const photo = async (n) => { const c = document.createElement('canvas'); c.width = 80; c.height = 60; const g = c.getContext('2d'); g.fillStyle = ['#c0392b', '#2980b9', '#27ae60'][n % 3]; g.fillRect(0, 0, 80, 60); const b = await new Promise((ok) => c.toBlob(ok, 'image/jpeg')); return new File([b], 'label' + n + '.jpg', { type: 'image/jpeg' }); };
const give = async (n) => { const dt = new DataTransfer(); for (let i = 0; i < n; i++) dt.items.add(await photo(i)); const want = Math.min(8, $$('.add__photo').length + n), input = $('input[type=file][multiple]'); input.files = dt.files; input.dispatchEvent(new Event('change', { bubbles: true })); await until('the photos', () => $$('.add__photo').length === want); };
const button = (label, root = document) => $$('button', root).find((b) => b.textContent.trim() === label);
const field = (label, root = document) => $$('.field', root).find((f) => f.querySelector('.field__label').firstChild.textContent.trim() === label);
const search = async (q) => { typeIn($('.add__search .field__control'), q); await until('no rows for ' + q, () => $('.add__row') || $('.add__none'), 6000); };
const waitPage = () => until('the page did not draw', () => $('.add__bar-text') && !document.querySelector('[aria-busy="true"]:not(button)'));
// the page starts its own alerts poll when alerts.js has loaded, with the real Hub, and poll() ignores a call while one is on its way: a
// poll the test starts at once can be dropped, and the stubbed answer then waits for the 10 s timer. Ask again until the stub is heard.
const alertsUntil = (what, fn) => until(what, () => fn() || (SW_ALERTS.poll(), false));
const newFilament = async (vendor, name, material, tare) => {
  button('New filament').click();
  const card = $$('.add__card').pop();
  typeIn(field('Brand', card).querySelector('input'), vendor);
  typeIn(field('Name', card).querySelector('input'), name);
  typeIn(field('Material', card).querySelector('input'), material);
  if (tare) typeIn(field('Empty spool weight', card).querySelector('input'), tare);
  return card;
};
const sent = [];                                                         // the bodies of the calls to `add`, in order
const gate = () => { let release; const wait = new Promise((r) => { release = r; }); return { wait, release }; };
const ITEMS = [{ index: 0, vendor: 'Elegoo', name: 'PLA Red', filament: 'new', filament_id: null, new_vendor: false, spools: 1, spool_ids: [], location: 'Sealed stock', placements: [{ location: 'Sealed stock', spools: 1, placed_by: null }], opened: false, remaining_g: 1000, problems: [] }];
const PREVIEWED = () => reply({ exit_code: 0, output: 'Would add 1 spool of Elegoo PLA Red', items: ITEMS, dry: true });
const ADDED = () => reply({ exit_code: 0, output: 'Added 1 spool of Elegoo PLA Red', spool_ids: [7], items: ITEMS.map((i) => ({ ...i, spool_ids: [7] })) });
const spyAdd = (answer) => { const real = window.fetch.bind(window); window.fetch = (u, i) => { if (String(u).includes('/api/add')) { sent.push(JSON.parse(i.body)); return answer ? answer(sent.length) : real(u, i); } return real(u, i); }; };
const SENT = 'spoolwarden.draft.add-sent';                                // where the page keeps the Add without an answer
// A Hub that knows save ids; `other` may answer the n-th call instead
const SAVES = (other) => spyAdd((n) => other(n) || (sent[n - 1].dry_run === true ? reply({ exit_code: 0, output: '', items: ITEMS, dry: true, save_replay_v1: true, save_sender: 'me' }) : ADDED()));
// What another tab writes: the value and the event the browser sends to this page. null: it is removed
const TELL = (key, value) => { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, JSON.stringify(value)); window.dispatchEvent(new StorageEvent('storage', { key, storageArea: localStorage })); };
const WHOLE = { vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', count: 1, net: 1000, tare: 160, density: 1.24, sealed: true };   // a card that can be added
const press = async (n) => { const b = $('.add__bar-btn'); await until('ready for call ' + n, () => !busy() && b.getAttribute('aria-disabled') !== 'true'); b.click(); await until('call ' + n, () => sent.length === n && !busy()); };
const busy = () => $('.add__bar-btn').getAttribute('aria-busy') === 'true';
const reading = async (answer) => { stub('read', answer); await give(2); button('Read labels').click(); };
"""

# Browser actions that bring each named audit scenario into its ready state.
READY = {
    "duplicate_with_defaults": r"""
  await waitPage();
  const settings = $('.add__group details');
  settings.open = true;
  const numbers = $$('input', settings).filter(el => el.type !== 'checkbox');
  typeIn(numbers[0], 'PETG'); typeIn(numbers[1], '2'); typeIn(numbers[2], '500');
  button('Save changes', settings).click();
  let prefs = JSON.parse(localStorage.getItem('spoolwarden.intake.defaults'));
  need('saved intake defaults', prefs.count === 2 && prefs.net === 500 && prefs.material === 'PETG');
  typeIn(numbers[1], '-1'); button('Save changes', settings).click();
  need('invalid default preserves saved values', JSON.parse(localStorage.getItem('spoolwarden.intake.defaults')).count === 2);
  const source = {inventory_authority:'fixture', spool:{id:1, remaining_weight:150, used_weight:850, first_used:'last year',
    location:'Printer slot', extra:{nfc_id:'old-tag'}, filament:{id:5, vendor:{name:'Maker'}, name:'Red',
    material:'PLA', weight:750, spool_weight:140, density:1.24}}};
  need('draft created', tabs.add.duplicate(source));
  const first = $('.add__card');
  const net = field('Net weight', first).querySelector('input');
  need('product metadata precedes defaults', net.value === '750' && field('Material', first).querySelector('input').value === 'PLA');
  need('count from defaults', field('Spools', first).querySelector('input').value === '2');
  typeIn(net, '620'); spyAdd(PREVIEWED); $('.add__bar-btn').click();
  await until('preview body', () => sent.length);
  const item = sent[0].items[0];
  need('explicit value wins and old state omitted', item.net === 620 && item.count === 2 && item.sealed &&
    !('id' in item || 'tag' in item || 'remaining_weight' in item || 'used_weight' in item || 'first_used' in item) &&
    item.location !== 'Printer slot' && sent[0].dry_run && sent[0].link_tag === null);
  button('New filament').click();
  const next = $$('.add__card').pop();
  need('defaults apply to new blank draft only', field('Net weight', next).querySelector('input').value === '500' && net.value === '620');
""",
    "hub_glance": r"""
  await waitPage();
  need('this address has a Hub page link', !!HUB_PAGE);
  need('the top bar links to the Hub page on every screen', !!$('.topbar__hubpage') && $('.topbar__hubpage').getAttribute('href') === HUB_PAGE);
  const hub = { name: 'Workshop hub', version: '0.6.2', newest: { version: '0.6.3', checked_at: 1700000000 }, update_available: true,
    checks: [{ group: 'storage', state: 'look', text: 'Storage is almost full', fix: 'Free some space.' }, { group: 'backup', state: 'ok', text: 'Backups are fine' }],
    getting_started: { done: 4, total: 8, hidden: false, finished: false }, features: [{ id: 'web', name: 'Web app', on: true }, { id: 'printers', name: 'Printers', on: false }],
    catalog: { version: '2026.11', checked_at: 1700000000 }, backup: { last_at: 1700000000, nightly: true }, reader: { engine: 'cloud', key_set: true },
    devices: [{ name: 'Sam phone', kind: 'phone', version: '0.6.2', last_seen: 1700000000, out_of_date: false, this: true }, { name: 'Shop PC', kind: 'slicer-sync', out_of_date: true, this: false }],
    records_kept: 12, hub_page: 'https://hub.local/setup' };
  let asked = 0; stub('hub', () => { asked++; return reply(hub); });
  hubCache = null; moreBtn.click();
  const rows = () => $$('dialog[open] .more__row').filter((r) => !r.hidden);
  await until('the Getting started line', () => rows().some((r) => r.textContent.includes('Getting started on the Hub: 4 of 8 done')));
  need('the Hub is asked once for the sheet', asked === 1);
  rows().find((r) => r.querySelector('.more__name').textContent === 'Hub').click();
  await until('the Hub screen', () => $('dialog[open] .hubglance') && $('dialog[open] .hubglance').textContent.includes('Records kept: 12'));
  const t = text('dialog[open] .hubglance');
  for (const want of ['Status', 'Storage is almost full', 'Free some space.', 'Getting started on the Hub: 4 of 8 done', 'Installed: 0.6.2', 'Newest: 0.6.3', 'Update available', 'Web app · On', 'Printers · Off',
    'Filament Catalog', 'Backups', 'nightly backup on', 'Label Reader', 'cloud · key set', 'Sam phone', 'this device', 'Shop PC', 'out of date', 'Recently added'])
    need('the Hub screen shows: ' + want, t.includes(want));
  need('each group says where to change it', $$('dialog[open] .hubglance__change').length === 9 && t.includes('Change this on the Hub page.'));
  need('no address or key of the Hub is listed but the links', !t.includes('192.168') && !/sk-/.test(t));
  need('Open the Hub page is at the end', $$('dialog[open] .hubglance__links a').length === 1 && $('dialog[open] .hubglance__links a').getAttribute('href') === HUB_PAGE);
""",
    "hub_glance_old_hub": r"""
  await waitPage();
  stub('hub', () => reply({ error: 'not found' }, 404));
  hubCache = null; moreBtn.click();
  await sleep(400);
  need('a Hub without the overview route shows no Getting started line', $$('dialog[open] .more__row').filter((r) => !r.hidden).every((r) => !r.textContent.includes('Getting started') && !r.textContent.includes('Spoolman')));
  $$('dialog[open] .more__row').find((r) => r.querySelector('.more__name').textContent === 'Hub').click();
  await until('the Hub screen says so', () => $('dialog[open] .hubglance') && text('dialog[open] .hubglance').includes('does not show its overview'));
""",
    "hub_glance_finished": r"""
  await waitPage();
  stub('hub', () => reply({ name: 'Workshop hub', version: '0.6.2', checks: [], features: [], devices: [], getting_started: { done: 8, total: 8, hidden: false, finished: true } }));
  hubCache = null; moreBtn.click();
  await sleep(400);
  need('a finished or hidden Getting started shows no line', $$('dialog[open] .more__row').filter((r) => !r.hidden).every((r) => !r.textContent.includes('Getting started') && !r.textContent.includes('Spoolman')));
""",
    "catalog_form": r"""
  await waitPage();
  const posted = [], gone = [];
  let list = [{ id: 'e1', brand: 'Acme', name: 'Red', material: 'PLA', added: 1700000000 }];
  stub('library/local', (u, i) => {
    if (String(u).endsWith('/remove')) { gone.push(String(u).split('/').slice(-2)[0]); list = list.filter((e) => e.id !== gone[gone.length - 1]); return reply({ removed: true }); }
    if (i && i.method === 'POST') {
      const b = JSON.parse(i.body); posted.push(b);
      if (b.material === 'Nylonish') return reply({ error: 'That entry is not valid.', problems: [{ field: 'material', text: 'Material is not one the catalog can use.' }] }, 400);
      list.push({ id: 'e' + (list.length + 1), brand: b.brand, name: b.name, material: b.material, added: 1700000100 }); return reply({ entry: list[list.length - 1] }, 201);
    }
    return reply({ entries: list, materials: ['PLA', 'PETG', 'Wood PLA'] });
  });
  const g = catalogGroup(); document.body.append(g);
  const f = (label) => $$('.field', g).find((x) => x.textContent.includes(label));
  const addBtn = button('Add', g);
  need('the form is Brand, Name, Material and Add, the rest closed under More (optional)', !!f('Brand') && !!f('Name') && !!f('Material') && !!addBtn && !$('details[open]', g) && $('details summary', g).textContent.includes('More (optional)'));
  await until('the Hub\'s own materials', () => $$('option', f('Material').querySelector('select')).some((o) => o.value === 'Wood PLA'));
  need('the list is the Hub\'s, with Other last', $$('option', f('Material').querySelector('select')).map((o) => o.textContent).join('|') === 'Choose…|PLA|PETG|Wood PLA|Other');
  addBtn.click();
  await until('the required errors', () => g.textContent.includes('Brand is required.') && g.textContent.includes('Name is required.'));
  need('nothing was posted', posted.length === 0);
  typeIn(f('Brand').querySelector('input'), 'Acme'); typeIn(f('Name').querySelector('input'), 'Blue');
  typeIn(f('Material').querySelector('select'), '__other__'); await until('the Other text', () => !$$('.field', g).find((x) => x.textContent.includes('Material (other)')).hidden);
  typeIn($$('.field', g).find((x) => x.textContent.includes('Material (other)')).querySelector('input'), 'Nylonish');
  $('details', g).open = true; typeIn(f('Nozzle temperature from').querySelector('input'), '240');
  addBtn.click();
  await until('the Hub\'s refusal on the field', () => g.textContent.includes('Material is not one the catalog can use.'));
  need('the form posted the three values and the number it was given', posted.length === 1 && posted[0].brand === 'Acme' && posted[0].name === 'Blue' && posted[0].material === 'Nylonish' && posted[0].nozzle_min === 240 && !('density' in posted[0]));
  typeIn(f('Material').querySelector('select'), 'PETG'); addBtn.click();
  await until('Added', () => g.textContent.includes('Added. Slicer presets are rebuilt in a minute.'));
  need('the second request names PETG and the form is empty again', posted[1].material === 'PETG' && f('Brand').querySelector('input').value === '');
  $$('summary', g).find((s) => s.textContent.includes('See custom entries')).click();
  await until('the list with the two entries', () => $$('.catalog__entry', g).length === 2);
  const mine = $$('.catalog__entry', g).find((e) => e.textContent.includes('Acme · Red'));
  button('Remove', mine).click();
  await until('the question', () => $('dialog[open]') && $('dialog[open]').textContent.includes('Remove Acme Red from your own entries? Slicer presets are rebuilt.'));
  button('Remove', $('dialog[open]')).click();
  await until('the entry is gone', () => gone.length === 1 && gone[0] === 'e1' && !$$('.catalog__entry', g).some((e) => e.textContent.includes('Acme · Red')));
  g.remove();
""",
    "alerts_banner": r"""
  await waitPage();
  const now = Date.now(), at = (m) => new Date(now - m * 60000).toISOString().replace(/\.\d+Z$/, 'Z');
  const ev = (id, kind, sev, m, data, cond) => ({ id, at: at(m), kind, severity: sev, subject: { type: 'printer', id: 'p-3', name: 'Workshop X1' }, actor: { type: 'hub' }, data,
    condition: cond ? { key: cond, state: 'raised' } : null, alert: true, title: '', text: '', action: { place: 'printer', id: 'p-3' } });
  const mine = [ev(5, 'print.runout', 'warn', 3, { job: 'bracket.3mf', percent: 41 }, 'print-paused:p-3')];
  let answer = { events: mine, next: 5, conditions: mine };
  stub('events', () => reply(answer));
  startAlerts();
  await alertsUntil('the banner', () => $('.alert-host .banner'));
  need('the host is at the top of the page, before the heading', $('.page').firstElementChild === $('.alert-host'));
  need('the banner names the alert, its sentence and the time', text('.alert-host .banner').includes('Filament ran out on Workshop X1') && text('.alert-host .banner').includes('bracket.3mf is paused at 41 %') && /since .*\d\d:\d\d/.test(text('.alert-host .banner')));
  need('one banner', $$('.alert-host .banner').length === 1);
  const more = [ev(6, 'print.failed', 'bad', 2, { job: 'cube.3mf', percent: 10, reason: 'cancelled' }), ev(7, 'storage.low', 'warn', 1, { free: 3e9, total: 20e9, percent: 85 }, 'storage-low')];
  answer = { events: [...mine, ...more], next: 7, conditions: [mine[0], more[1]] };
  await alertsUntil('the third alert is one line', () => $('.alert-host .alert-more'));
  need('two banners and one line for the rest', $$('.alert-host .banner').length === 2 && text('.alert-more') === '1 more alert');
  need('the most serious first', text('.alert-host .banner').includes('Print stopped on Workshop X1'));
  $('.alert-more button').click();
  await until('the list', () => $('dialog[open] .alert-list'));
  need('the Alerts list holds the raised conditions and the moments', $$('dialog[open] .alert-row').length >= 3 && text('dialog[open]').includes('Storage on the Hub is almost full'));
  $('dialog[open]').close();
  const g = alertsGroup((title, ...kids) => { const x = document.createElement('section'); x.append(...kids.filter(Boolean)); return x; });
  const recent = button('Recent alerts', g);
  need('Settings has the Recent alerts button', !!recent);
  document.body.append(g); recent.click();
  await until('the list from Settings', () => $('dialog[open] .alert-list')); $('dialog[open]').close(); g.remove();
""",
    "alerts_clear": r"""
  await waitPage();
  const now = Date.now(), at = (m) => new Date(now - m * 60000).toISOString().replace(/\.\d+Z$/, 'Z');
  const raised = { id: 5, at: at(3), kind: 'print.runout', severity: 'warn', subject: { type: 'printer', id: 'p-3', name: 'Workshop X1' }, actor: { type: 'hub' },
    data: { job: 'bracket.3mf', percent: 41 }, condition: { key: 'print-paused:p-3', state: 'raised' }, alert: true, title: '', text: '', action: { place: 'printer', id: 'p-3' } };
  let answer = { events: [raised], next: 5, conditions: [raised] };
  stub('events', () => reply(answer));
  startAlerts();
  await alertsUntil('the banner', () => $('.alert-host .banner'));
  // the clearing event is not an alert (alert false) and still reaches the page; the condition is gone from the raised ones
  const clearing = { id: 6, at: at(0), kind: 'print.resumed', severity: 'ok', subject: raised.subject, actor: { type: 'hub' }, data: {},
    condition: { key: 'print-paused:p-3', state: 'cleared' }, alert: false, title: '', text: '', action: null };
  answer = { events: [raised, clearing], next: 6, conditions: [] };
  await alertsUntil('the banner closes on its clearing event', () => !$('.alert-host .banner'));
  need('the clearing event was kept by the page, not filtered out', SW_ALERTS.state().events.some((e) => e.id === 6 && e.kind === 'print.resumed'));
""",
    "alerts_restored_hub": r"""
  await waitPage();
  const now = Date.now(), at = (m) => new Date(now - m * 60000).toISOString().replace(/\.\d+Z$/, 'Z');
  const ev = (id, printer) => ({ id, at: at(2), kind: 'print.failed', severity: 'bad', subject: { type: 'printer', id: 'p-' + id, name: printer }, actor: { type: 'hub' },
    data: { job: 'cube.3mf', percent: 10, reason: 'cancelled' }, condition: null, alert: true, title: '', text: '', action: { place: 'printer', id: 'p-' + id } });
  let answer = { events: [ev(50, 'Before the restore')], next: 50, conditions: [] };
  stub('events', () => reply(answer));
  startAlerts();
  await alertsUntil('the first banner', () => text('.alert-host .banner').includes('Before the restore'));
  need('the page holds the cursor 50', SW_ALERTS.state().cursor === 50);
  answer = { events: [ev(2, 'After the restore')], next: 2, conditions: [] };      // a restored or reinstalled Hub: its ids start again, lower
  await alertsUntil('the page starts over and shows the new Hub\'s alert', () => text('.alert-host .banner').includes('After the restore') && SW_ALERTS.state().cursor === 2);
  need('nothing of the old Hub is kept', !SW_ALERTS.state().events.some((e) => e.id === 50));
""",
    "alerts_none": r"""
  await waitPage();
  stub('events', () => reply({ error: 'not found' }, 404));
  startAlerts(); await sleep(500);
  need('a Hub without the events route shows no banner and no line', !$('.alert-host .banner') && !$('.alert-host .alert-more'));
  need('an empty host takes no room', getComputedStyle($('.alert-host')).display === 'none');
""",
    "empty": r"""
  await waitPage();
  need('the intro', text('.add__intro').includes('Nothing is saved until you preview and press Add.'));
  need('the empty state', text('.add').includes('No spools yet. Photograph the labels, or find a filament you already have.'));
  need('the bar says what to do', text('.add__bar-text') === 'Add a spool first: photograph a label or find a filament.');
  need('Preview is aria-disabled and described by the bar', $('.add__bar-btn').getAttribute('aria-disabled') === 'true' && $('.add__bar-btn').getAttribute('aria-describedby') === $('.add__bar-text').id);
  need('the photo group comes first', $('.add__inputs').firstElementChild.querySelector('.add__buttons'));
  need('Read labels says why', text('.add__read').includes('Add a photo first.') && $('.add__read .btn').getAttribute('aria-disabled') === 'true');
  need('the title takes the focus order: one h1', $$('h1').length === 1);
""",
    "results": r"""
  await waitPage(); await search('pla');
  need('two rows for pla', $$('.add__row').length === 2);
  need('a swatch and a filament number in a row', $('.add__row .swatch') && /^F\d+$/.test(text('.add__row-id')));
  need('the row says material, weight and spools', /PLA · 1000 g · 1 spool/.test(text('.add__row-text')));
  typeIn($('.add__search .field__control'), 'zzzz');
  await until('no match', () => $('.add__none'), 6000);
  need('no match says so, with the button', text('.add__none').startsWith('No filament matches. Use New filament.') && button('New filament', $('.add__none')));
""",
    "cards": r"""
  await waitPage(); await search('pla');
  $('.add__row').click();
  await newFilament('', '', '');
  const cards = $$('.add__card');
  need('two cards', cards.length === 2);
  need('the first is collapsed and the second open', cards[0].querySelector('.add__body').hidden && !cards[1].querySelector('.add__body').hidden);
  need('the first says existing filament', /Existing filament F\d+/.test(cards[0].textContent));
  need('the second says what it needs', cards[1].textContent.includes('Needs: Brand, Name, Material'));
  need('the bar names the spool', text('.add__bar-text') === 'Spool 2 needs: Brand, Name, Material.');
  $('.add__bar-btn').click();
  need('pressing Preview focuses Brand', document.activeElement.closest('.field').querySelector('.field__label').textContent.startsWith('Brand'));
  $('button[aria-label="Edit Polymaker PolyTerra PLA Charcoal Black"]').click();
  need('the expand button opens the card', !cards[0].querySelector('.add__body').hidden);
""",
    "photos": r"""
  await waitPage(); await give(2);
  await until('two photos', () => $$('.add__photo').length === 2);
  need('the count', text('.add__photo-count') === '2 of 8 photos');
  need('Read labels is the filled button now', button('Read labels').classList.contains('btn--primary') && !button('Take photo').classList.contains('btn--primary'));
  need('a thumbnail and its own remove button', $('.add__thumb').getAttribute('aria-label') === 'Photo 1 of 2, enlarge' && $$('.add__photo .btn--icon')[1].getAttribute('aria-label') === 'Remove photo 2 of 2');
  typeIn($('.add__read').closest('.group__body').querySelector('textarea'), 'e.g. 3 of the grey ones');
  need('Read labels is available', $('.add__read .btn').getAttribute('aria-disabled') !== 'true');
""",
    "photo_limit": r"""
  await waitPage(); await give(8);
  await until('eight photos', () => $$('.add__photo').length === 8);
  need('the count', text('.add__photo-count') === '8 of 8 photos');
  need('both buttons say why', ['Take photo', 'Choose photos'].every((l) => button(l).getAttribute('aria-disabled') === 'true') && text('.add__limit') === '8 photos at a time. Remove one to add another.');
  await give(1);
  need('a ninth is not added', $$('.add__photo').length === 8);
""",
    "photo_viewer": r"""
  await waitPage(); await give(2);
  await until('two photos', () => $$('.add__photo').length === 2);
  $$('.add__thumb')[1].click();
  await until('the viewer', () => $('dialog[open] .add__big'));
  need('titled by position, with Remove this photo and Close', text('dialog[open] .sheet__title') === 'Photo 2 of 2' && button('Remove this photo') && button('Close', $('dialog[open]')));
""",
    "photo_removed": r"""
  await waitPage(); await give(3);
  await until('three photos', () => $$('.add__photo').length === 3);
  $$('.add__photo .btn--icon')[1].click();
  need('two left and the toast offers Undo', $$('.add__photo').length === 2 && button('Undo', $('.toasts')));
  button('Undo', $('.toasts')).click();
  need('Undo puts it back', $$('.add__photo').length === 3);
  $$('.add__photo .btn--icon')[0].click();
""",
    "reading": r"""
  await waitPage(); stub('read', () => new Promise(() => {})); await give(2);
  button('Read labels').click();
  await until('the reading line', () => text('.add__read').includes('The Label Reader is reading 2 photos… (up to a minute)'));
  need('the button shows Reading…', button('Reading…') && button('Reading…').getAttribute('aria-busy') === 'true');
  need('the bar waits for the Label Reader', text('.add__bar-text') === 'Wait for the Label Reader.');
  need('the photo buttons stay usable', button('Choose photos').getAttribute('aria-disabled') !== 'true');
""",
    "read_summary": r"""
  await waitPage(); await reading(() => reply(%(READING)s));
  await until('the cards', () => $$('.add__card').length === 2);
  const found = $('.group[aria-labelledby]:not(.add__group:first-child)') && $$('.group').find((g) => g.textContent.includes('What the Label Reader found'));
  need('the summary group', found);
  const t = found.textContent.replace(/\s+/g, ' ');
  for (const part of ['Found 2 spools in 2 photos.', 'Label Reader: Cloud (Claude) · model-name', 'Low: check Empty spool weight', 'Medium: Colour, Density', 'Not on the label: Price per kg',
    'The Label Reader asks', 'Are the two orange spools the same lot?', 'Tag 04:77:90:E was tapped 40 s before the photos on the Weigh Station', 'Weigh Station scale: 1212 g, 8 s ago (not used: only for one opened spool).'])
    need('the summary says "' + part + '"', t.includes(part));
  need('Details hold the tokens', found.querySelector('details').textContent.includes('1800 tokens in (1200 cached), 240 out'));
  const [one, two] = $$('.add__card');
  need('both cards open: both need a look', !one.querySelector('.add__body').hidden && !two.querySelector('.add__body').hidden);
  need('the colour carries its Medium mark', field('Colour', one).querySelector('.add__mark').textContent.includes('Medium'));
  need('the reader\'s colour name and family are read facts', field('Colour', one).textContent.includes('Colour: Charcoal (black)'));
  need('a medium field says to check it', field('Colour', one).textContent.includes('The Label Reader was not sure: check this.'));
  need('an estimate says so', field('Density', one).textContent.includes('Estimated by the Label Reader: not printed on the label.'));
  need('a low field has the Low mark', field('Empty spool weight', two).querySelector('.add__mark').textContent.includes('Low: check this'));
  need('not on the label has its mark', field('Price per kg', two).querySelector('.add__mark').textContent.includes('Not on the label'));
  need('the price line is the helper', field('Price per kg', one).textContent.includes('From the label: $19.99/kg - order of 2026-10-02'));
  need('the sealed reason is under the toggle', two.textContent.includes('Label Reader: The bag is closed.'));
  need('an opened spool has its weight', field('Weight with spool', one) && !field('Weight with spool', one).hidden && field('Weight with spool', two).hidden);
  need('the summary line of a card', one.querySelector('.add__sum').textContent.includes('Opened, 1212 g on the scale'));
  need('the bar counts the fields to check', text('.add__bar-text') === '3 fields to check · 3 spools · not previewed');
  typeIn(field('Colour', one).querySelector('input'), '#2B2B2F');
  need('an edit clears the mark and the hint', !field('Colour', one).querySelector('.add__mark') && !field('Colour', one).textContent.includes('not sure'));
""" % {"READING": json.dumps(READING)},
    "read_unrated": r"""
  await waitPage(); await reading(() => reply(%(UNRATED)s));
  await until('the cards', () => $$('.add__card').length === 2);
  const found = $$('.group').find((g) => g.textContent.includes('What the Label Reader found')).textContent.replace(/\s+/g, ' ');
  need('not rated, then the medium fields', found.includes('Not rated') && found.includes('Medium: Colour, Density'));
  need('the reader says it does not rate', found.includes('This reader does not say how sure it is. Check the values against the label.'));
  need('no High mark on an unrated field', !$$('.add__card .status').some((s) => s.textContent.trim() === 'High'));
""" % {"UNRATED": json.dumps(UNRATED)},
    "read_limit": r"""
  await waitPage(); stub('read', () => reply({ error: "Today's label reads on the Hub are used up." }, 429)); await give(2);
  button('Read labels').click();
  await until('the line', () => $('.add__read [data-state=bad]') && text('.add__read [data-state=bad]'));
  need('the Hub text, then the way on', text('.add__read').includes("Today's label reads on the Hub are used up. Add by hand, or try again tomorrow."));
  need('the photos are kept', $$('.add__photo').length === 2);
""",
    "read_failed": r"""
  await waitPage(); stub('read', () => reply({ error: 'The Label Reader did not answer.', read_id: null }, 502)); await give(2);
  button('Read labels').click();
  await until('the line', () => $('.add__read [data-state=bad]') && text('.add__read [data-state=bad]'));
  need('the Hub text, then the photos are kept, with Try again', text('.add__read').includes('The Label Reader did not answer. Your photos and edits are kept.') && button('Try again', $('.add__read')));
""",
    "read_replace": r"""
  await waitPage(); await reading(() => reply(%(READING)s));
  await until('the cards', () => $$('.add__card').length === 2);
  typeIn(field('Brand', $$('.add__card')[0]).querySelector('input'), 'Polymaker Edited');
  button('Read labels').click();
  await until('the sheet', () => $('dialog[open]'));
  need('it asks before replacing', text('dialog[open] .dialog__title') === 'Replace the spools from the last read?' && text('dialog[open] .dialog__text').startsWith('You changed 1 spool from the last read.'));
  need('Keep them and Read and replace', button('Keep them', $('dialog[open]')) && button('Read and replace', $('dialog[open]')));
""" % {"READING": json.dumps(READING)},
    "preview": r"""
  await waitPage(); await search('galaxy'); $('.add__row').click();
  need('ready to preview', text('.add__bar-text') === '1 spool · not previewed');
  $('.add__bar-btn').click();
  await until('the preview', () => $('.add__result-row'));
  need('the result group', text('.add__results').includes('Existing filament F') && text('.add__results').includes('1 spool') && text('.add__results').includes('Sealed'));
  await until('the line under the button', () => text('.add').includes('Preview ready. Nothing is saved yet.'));      // the shared result line is drawn a moment after the rows
  need('nothing is saved yet', text('.add').includes('Nothing is saved yet.') && text('.add').includes('Preview ready. Nothing is saved yet.'));
  need('the bar offers Add', text('.add__bar-text') === 'Preview ready: 1 spool.' && $('.add__bar-btn').textContent.trim() === 'Add 1 spool');
  need('the Hub text is under the line', $('.add__results').closest('.group').querySelector('.code'));
  typeIn(field('Net weight', $('.add__card')).querySelector('input'), '900');
  need('an edit makes it out of date', text('.add__bar-text') === 'You changed spool 1. Preview again.' && $('.add__bar-btn').textContent.trim() === 'Preview' && !$('.add__result-row'));
  $('.add__bar-btn').click();
  await until('the preview again', () => $('.add__result-row'));
""",
    "preview_problems": r"""
  // a problem only the Hub finds: an opened spool weighing less than its empty spool (a blank tare is no problem
  // since X0064, and the page itself refuses a tare of 0 or less)
  await waitPage(); const card = await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.toggle__input', card).click();                                                    // opened
  typeIn(field('Weight with spool', card).querySelector('input'), '100');
  need('the card is ready for Preview', text('.add__bar-text') === '1 spool · not previewed');
  $('.add__bar-btn').click();
  await until('the problem at its field', () => { const f = field('Weight with spool'); return f && !f.querySelector('.field__error').hidden; });
  need('the sentence is at the field, which has the focus', field('Weight with spool').querySelector('.field__error').textContent.includes('above the spool') && document.activeElement === field('Weight with spool').querySelector('input'));
  need('the bar says what to do', text('.add__bar-text') === 'The Hub found problems. Fix them and preview again.');
  need('no results beside the problems', !$('.add__result-row'));
  typeIn(field('Weight with spool').querySelector('input'), '1200');
  need('an edit clears the sentence', field('Weight with spool').querySelector('.field__error').hidden);
""",
    "added": r"""
  const stamp = String(Date.now());                          // each pass of the run adds a brand and a filament of its own
  await waitPage(); await newFilament('Elegoo' + stamp, 'PLA Red' + stamp, 'PLA', '160');
  $('.add__bar-btn').click();
  await until('the preview', () => $('.add__result-row'));
  need('a new filament, and a new brand', text('.add__results').includes('New filament') && text('.add__results').includes('New brand'));
  $('.add__bar-btn').click();
  await until('the add', () => $('.add__added .group') && text('.add__added').includes('Added 1 spool:'));
  const done = text('.add__added');
  need('the group says what was added', done.includes('Spools added') && /Added 1 spool: \d+\./.test(done));
  need('new filaments need a preset line', done.includes('1 new filament needs a preset line.') && button('Set up Slicer presets', $('.add__added')));
  need('the add is cleared', !$$('.add__card').length && text('.add__bar-text') === 'Add a spool first: photograph a label or find a filament.');
  need('no draft is left', !localStorage.getItem('spoolwarden.draft.add'));
""",
    "draft": r"""
  await waitPage();
  if (!localStorage.getItem('spoolwarden.draft.add')) {               // the first pass keeps a draft; the later passes load it
    await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
    await until('the draft is kept', () => localStorage.getItem('spoolwarden.draft.add'));
    return;
  }
  need('the draft banner', text('.add__draft').includes('You have a draft from') && /1 spool\./.test(text('.add__draft')));
  need('Restore them and Discard', button('Restore them', $('.add__draft')) && button('Discard', $('.add__draft')));
  need('the Add destination has its badge', $('.nav__item[href="#add"] .nav__badge').textContent === '1' && $('.nav__item[href="#add"]').getAttribute('aria-label') === 'Add, 1 spool waiting');
  need('nothing is drawn yet', !$$('.add__card').length);
""",
    "draft_restored": r"""
  await waitPage();
  if (!localStorage.getItem('spoolwarden.draft.add')) {
    await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
    await until('the draft is kept', () => localStorage.getItem('spoolwarden.draft.add'));
    return;
  }
  button('Restore them').click();
  await until('the card', () => $$('.add__card').length === 1);
  need('the values are back', field('Brand', $('.add__card')).querySelector('input').value === 'Elegoo' && field('Empty spool weight', $('.add__card')).querySelector('input').value === '160');
  need('the banner is gone and the bar is not previewed', !button('Discard', $('.add__draft')) && text('.add__bar-text') === '1 spool · not previewed');
""",
    "draft_discard": r"""
  await waitPage();
  if (!localStorage.getItem('spoolwarden.draft.add')) {
    await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
    await until('the draft is kept', () => localStorage.getItem('spoolwarden.draft.add'));
    return;
  }
  button('Discard', $('.add__draft')).click();
  await until('the sheet', () => $('dialog[open]'));
  need('it asks', text('dialog[open] .dialog__title') === 'Discard this add?' && text('dialog[open] .dialog__text').startsWith('The 1 spool in this browser is deleted.') && button('Keep', $('dialog[open]')));
""",
    "draft_other_tab": r"""
  await waitPage(); await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  window.dispatchEvent(new StorageEvent('storage', { key: 'spoolwarden.draft.add', storageArea: localStorage }));
  need('this tab says it no longer keeps the draft', text('.add__notes').includes('This add is also open in another tab, which now keeps it. Reload this tab to continue here.'));
""",
    "draft_no_storage": r"""
  await waitPage();
  Storage.prototype.setItem = function () { throw new DOMException('full', 'QuotaExceededError'); };
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  await until('the notice', () => text('.add__notes').includes('This browser cannot keep a draft. Finish before leaving the page.'), 4000);
""",
    "card_removed": r"""
  await waitPage(); await search('pla'); $('.add__row').click();
  button('Remove', $('.add__card')).click();
  need('the card is gone and the toast offers Undo', !$$('.add__card').length && button('Undo', $('.toasts')));
  button('Undo', $('.toasts')).click();
  need('Undo puts it back', $$('.add__card').length === 1);
""",
    "sends": r"""
  await waitPage(); spyAdd(); const stamp = String(Date.now());
  const card = await newFilament('Elegoo' + stamp, 'PLA Red' + stamp, 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('the preview sends dry_run true, no tag and no read', sent.length === 1 && sent[0].dry_run === true && sent[0].link_tag === null && sent[0].read_id === null && sent[0].items.length === 1);
  const it = sent[0].items[0];
  need('the page\'s own keys stay home', !Object.keys(it).some((k) => k[0] === '_'));
  need('the values are the card\'s', it.vendor === 'Elegoo' + stamp && it.name === 'PLA Red' + stamp && it.material === 'PLA' && it.count === 1 && it.net === 1000 && it.tare === 160 && it.density === 1.24 && it.sealed === true && it.location === 'Sealed stock' && it.hand === true && it.match === 'new filament');
  $('.add__bar-btn').click(); await until('the add', () => text('.add__added').includes('Added 1 spool:'));
  need('the add sends the same items with dry_run false', sent.length === 2 && sent[1].dry_run === false && JSON.stringify(sent[1].items) === JSON.stringify(sent[0].items));
""",
    "save_lost": r"""
  await waitPage(); SAVES((n) => n === 2 || n === 3 ? reply({ error: 'Lost reply' }, 500) : null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  await press(1); await press(2);
  const first = JSON.stringify(sent[1]), id = sent[1].save_replay_v1.save_id;
  need('a preview has no id and an Add has one, in its envelope only', sent[0].items && !sent[0].save_id && Object.keys(sent[1]).length === 1 && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id));
  need('it says whose it is and what it adds', sent[1].save_replay_v1.save_sender === 'me' && JSON.stringify(sent[1].save_replay_v1.items) === JSON.stringify(sent[0].items));
  need('the bar offers the same Add', $('.add__bar-btn').textContent.trim() === 'Try again' && text('.add__bar-text').startsWith('Your last Add has no answer yet.'));
  need('its card cannot be changed', $('.add__card').inert);
  typeIn(field('Net weight', $('.add__card')).querySelector('input'), '900');
  await newFilament('Prusament', 'PETG Blue', 'PETG', '200');
  await press(3); await press(4);
  need('the same bytes every time', JSON.stringify(sent[2]) === first && JSON.stringify(sent[3]) === first);
  await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('only its own card is gone and nothing waits', $$('.add__card').length === 1 && $('.add__card').textContent.includes('PETG Blue') && !$('.add__card').inert && !localStorage.getItem(SENT));
  await press(5); await press(6);
  need('the next Add has an id of its own', sent[4].dry_run && sent[5].save_replay_v1.save_id !== id);
""",
    "save_lost_reload": r"""
  await waitPage(); const mark = 's62-reload';
  if (!sessionStorage.getItem(mark)) {                         // the first pass loses the answer; the next ones load the page again
    SAVES((n) => n === 2 ? reply({ error: 'Lost reply' }, 500) : null);
    await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2);
    need('the Add without an answer is kept', !!localStorage.getItem(SENT));
    sessionStorage.setItem(mark, JSON.stringify(sent[1])); return;
  }
  SAVES(() => null);
  if (!localStorage.getItem(SENT)) { need('a finished Add is not offered again', !text('.add__bar-text').includes('no answer')); return; }
  need('the Add waits after a reload', $('.add__bar-btn').textContent.trim() === 'Try again');
  button('Restore them', $('.add__draft')).click(); await until('the card', () => $('.add__card'));
  need('a restored card of it cannot be changed', $('.add__card').inert);
  await press(1);
  need('exactly the request of before the reload', JSON.stringify(sent[0]) === sessionStorage.getItem(mark));
  await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('its card and its draft are gone', !$('.add__card') && !localStorage.getItem('spoolwarden.draft.add') && !localStorage.getItem(SENT));
""",
    "save_lost_unrestored": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add', mark = 's62-unrestored';
  if (!sessionStorage.getItem(mark)) {
    sessionStorage.setItem(mark, '1'); SAVES((n) => n === 2 ? reply({ error: 'Lost reply' }, 500) : null);
    await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2);
    need('the Add without an answer is kept', !!localStorage.getItem(SENT)); return;
  }
  if (!localStorage.getItem(SENT)) return;
  SAVES(() => null); await press(1); await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('the draft that was not restored does not offer the saved spools again', !localStorage.getItem(KEY) && !button('Restore them'));
""",
    "save_answers": r"""
  await waitPage(); let state = 'none';
  SAVES((n) => n === 2 || n === 4 ? reply({ error: 'Refused', save_state: state }, state === 'open' ? 503 : 409) : null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  const waits = () => !!localStorage.getItem(SENT);
  await press(1); await press(2);
  await until('the refusal is shown', () => text('.add').includes('Nothing was added.'));     // a result's words come a moment after the button is free
  need('nothing was saved: the id is free and the card can be changed', !waits() && !$('.add__card').inert && text('.add').includes('Nothing was added.') && $('.add__bar-btn').textContent.trim() === 'Preview');
  state = 'over'; await press(3); await press(4);
  need('a save that is over is not sent again', !waits() && !text('.add').includes('Nothing was added.') && $('.add__bar-btn').textContent.trim() === 'Preview');
  need('each has an id of its own', sent[1].save_replay_v1.save_id !== sent[3].save_replay_v1.save_id);
""",
    "save_open": r"""
  await waitPage(); SAVES((n) => n >= 2 ? reply({ error: 'The inventory has not answered.', save_state: 'open' }, 503) : null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2); await press(3);
  need('the same save', JSON.stringify(sent[1]) === JSON.stringify(sent[2]) && !!localStorage.getItem(SENT));
  button('Discard').click(); await until('the sheet', () => $('dialog[open]'));
  need('it warns', text('dialog[open] .dialog__text').startsWith('These spools may be in the list already.'));
  button('Discard', $('dialog[open]')).click(); await until('it is gone', () => !localStorage.getItem(SENT));
  need('the card is free again', !$('.add__card').inert && $('.add__bar-btn').textContent.trim() === 'Preview');
""",
    "save_older_hub": r"""
  await waitPage(); spyAdd((n) => n % 2 ? PREVIEWED() : reply({ error: 'Lost reply' }, 500));
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2);
  need('a Hub without ids gets the Add it knows', sent[1].items && sent[1].dry_run === false && !('save_replay_v1' in sent[1]) && !localStorage.getItem(SENT));
  need('and the bar asks for a preview as before', $('.add__bar-btn').textContent.trim() === 'Preview');
""",
    "save_older_hub_later": r"""
  await waitPage(); SAVES((n) => n === 2 ? reply({ error: 'Lost reply' }, 500) : n === 3 ? reply({ error: 'Nothing to add.' }, 400) : null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2); await press(3);
  need('a refusal that does not name the save does not free it', !!localStorage.getItem(SENT) && JSON.stringify(sent[2]) === JSON.stringify(sent[1]) && $('.add__card').inert);
  localStorage.removeItem(SENT);                               // the next pass of the run starts without it
""",
    "save_other_tab": r"""
  await waitPage(); SAVES(() => null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1);
  const theirs = { v: 1, id: 'theirs', count: 2, body: { save_replay_v1: { items: [], save_id: 'theirs' } } };
  localStorage.setItem(SENT, JSON.stringify(theirs));
  await press(2);
  need('the Add of another tab goes first, as it was', JSON.stringify(sent[1]) === JSON.stringify(theirs.body));
  await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('this tab keeps its card', $$('.add__card').length === 1 && !localStorage.getItem(SENT));
""",
    "save_closed_tab": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add'; SAVES(() => null);
  const sender = { save_replay_v1: { items: [], save_id: 'theirs' } }, card = (name, more) => ({ ...WHOLE, name, ...more });
  TELL(KEY, { v: 1, tab: 'closed', started: Date.now(), changed: Date.now(), items: [card('Sent', { _save: 'theirs' }), card('Not sent')], note: '' });
  TELL(KEY + '-new', { v: 1, tab: 'closed', started: Date.now(), changed: Date.now(), items: [card('Sent', { _save: 'theirs' })], note: '' });
  TELL(SENT, { v: 1, id: 'theirs', count: 1, body: sender });
  await press(1); await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('the Add of the closed tab was sent as it was', JSON.stringify(sent[0]) === JSON.stringify(sender) && !localStorage.getItem(SENT));
  need('its saved spool is in no draft, the other one is', JSON.parse(localStorage.getItem(KEY)).items.map((i) => i.name).join() === 'Not sent' && !localStorage.getItem(KEY + '-new'));
  localStorage.removeItem(KEY);                                // the next pass of the run starts without it
""",
    "save_offered_elsewhere": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add', mark = 's63-offered';
  const draft = (...items) => ({ v: 1, tab: 'other', started: Date.now(), changed: Date.now(), items, note: '' });
  if (!sessionStorage.getItem(mark)) {                         // another tab's Add waits; the next passes load the page meanwhile
    sessionStorage.setItem(mark, '1');
    localStorage.setItem(KEY, JSON.stringify(draft({ ...WHOLE, _save: 'theirs' })));
    localStorage.setItem(SENT, JSON.stringify({ v: 1, id: 'theirs', count: 1, body: { save_replay_v1: { items: [], save_id: 'theirs' } } })); return;
  }
  if (sessionStorage.getItem(mark) === '2') { need('a finished Add is not offered', !button('Restore them')); return; }
  sessionStorage.setItem(mark, '2');
  need('it is offered while it waits', button('Restore them') && $('.add__bar-btn').textContent.trim() === 'Try again');
  TELL(KEY, draft({ ...WHOLE, name: 'Not sent' })); TELL(SENT, null);
  need('what the other tab has left is offered', text('.add__draft').includes('1 spool') && $('.add__bar-btn').textContent.trim() === 'Preview');
  button('Restore them').click(); await until('the card', () => $('.add__card'));
  need('only the spool that was not saved comes back', $$('.add__card').length === 1 && field('Name', $('.add__card')).querySelector('input').value === 'Not sent');
  localStorage.removeItem(KEY);
""",
    "save_offered_then_done": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add', mark = 's63-done';
  if (!sessionStorage.getItem(mark)) {
    sessionStorage.setItem(mark, '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, tab: 'other', started: Date.now(), changed: Date.now(), items: [{ ...WHOLE, _save: 'theirs' }], note: '' }));
    localStorage.setItem(SENT, JSON.stringify({ v: 1, id: 'theirs', count: 1, body: { save_replay_v1: { items: [], save_id: 'theirs' } } })); return;
  }
  if (!localStorage.getItem(KEY)) return;
  TELL(KEY, null); TELL(SENT, null);                           // the other tab got its answer
  need('the finished Add is not offered again', !button('Restore them') && !text('.add__bar-text').includes('no answer'));
""",
    "save_no_storage": r"""
  await waitPage(); Storage.prototype.setItem = function () { throw new DOMException('full', 'QuotaExceededError'); };
  SAVES((n) => n === 2 ? reply({ error: 'Lost reply' }, 500) : null);
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await press(1); await press(2);
  need('the page says that it cannot keep anything', text('.add__notes').includes('Finish before leaving the page.'));
  await press(3);
  need('within the page the same Add is sent again', JSON.stringify(sent[2]) === JSON.stringify(sent[1]));
""",
    "save_tag": r"""
  await waitPage(); const READ = { items: [{ vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', count: 1, net: 1000, tare: 160, sealed: true }], read_id: 'r1', tag: { nfc_id: '04:A2:2B:33:44:55:66' } };
  stub('read', () => reply(READ)); await give(1); button('Read labels').click(); await until('the card', () => $('.add__card'));
  SAVES((n) => n === 2 ? reply({ error: 'Another tag is on the reader now.', code: 'tap_changed', save_state: 'none' }, 409)
    : n === 4 ? reply({ exit_code: 0, output: '', spool_ids: [7], items: ITEMS, tag_text: 'Spool 7 is saved, but its tag is not linked.', finishing: true }) : null);
  await press(1); await press(2);
  need('the tag was sent', sent[1].save_replay_v1.link_tag === READ.tag.nfc_id);
  button('Add without the tag').click(); await until('the preview', () => sent.length === 3 && !busy());
  need('without the tag it is previewed first', sent[2].dry_run === true && sent[2].link_tag === null);
  await press(4);
  need('and is a save of its own', sent[3].save_replay_v1.link_tag === null && sent[3].save_replay_v1.save_id !== sent[1].save_replay_v1.save_id);
  await until('the notes', () => text('.add__added').includes('its tag is not linked') && text('.add__added').includes('The Hub is still writing the history.'));
""",
    "save_tag_preview": r"""
  await waitPage(); const READ = { items: [{ vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', count: 1, net: 1000, tare: 160, sealed: true }], read_id: 'r1', tag: { nfc_id: '04:A2:2B:33:44:55:66' } };
  stub('read', () => reply(READ)); await give(1); button('Read labels').click(); await until('the card', () => $('.add__card'));
  SAVES((n) => n === 1 ? reply({ exit_code: 0, output: '', items: ITEMS, dry: true, save_replay_v1: true, save_sender: 'me', tag_text: 'This tag is on spool 3.' }) : null);
  await press(1);
  need('the preview is shown and says what the tag would do', text('.add').includes('This tag is on spool 3.') && !text('.add').includes('could not'));
  button('Add without the tag').click(); await until('the preview without it', () => sent.length === 2 && !busy());
  need('it is previewed again without the tag', sent[1].dry_run === true && sent[1].link_tag === null && !text('.add').includes('This tag is on spool 3.'));
""",
    "edit_during_add": r"""
  await waitPage(); const g = gate(); let n = 0;
  stub('add', async () => { n++; if (n === 2) await g.wait; return n === 1 ? PREVIEWED() : ADDED(); });
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  $('.add__bar-btn').click(); await until('the add is under way', busy);
  typeIn(field('Net weight', $('.add__card')).querySelector('input'), '900');          // an edit while the Hub writes
  button('New filament').click();
  g.release();
  await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('the result is the Add\'s, not "null"', text('.add__added').includes('Spools added') && !text('.add__added').split(' ').includes('null') && !text('.add').includes('null'));
  need('the sent card is gone, the one added meanwhile stays (it was not sent)', $$('.add__card').length === 1 && $('.add__card').textContent.includes('New spool') && !!localStorage.getItem('spoolwarden.draft.add'));
  need('nothing offers a second Add of the sent spool: the bar asks for a preview', $('.add__bar-btn').textContent.trim() === 'Preview' && n === 2);
""",
    "edit_during_preview": r"""
  await waitPage(); const g = gate(); let n = 0; const bodies = [];
  stub('add', async (u, i) => { bodies.push(JSON.parse(i.body)); n++; if (n === 1) await g.wait; return PREVIEWED(); });
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview is under way', busy);
  typeIn(field('Spools', $('.add__card')).querySelector('input'), '3');
  g.release(); await until('the answer', () => !busy());
  need('what was checked is not taken as previewed', text('.add__bar-text') === 'You changed spool 1. Preview again.' && $('.add__bar-btn').textContent.trim() === 'Preview' && !$('.add__result-row'));
  $('.add__bar-btn').click(); await until('the second preview', () => $('.add__result-row'));
  need('it checks the spools as they are now, and still only previews', bodies.length === 2 && bodies[1].dry_run === true && bodies[1].items[0].count === 3 && text('.add__bar-text') === 'Preview ready: 3 spools.');
""",
    "add_failed": r"""
  await waitPage(); const bodies = [];
  stub('add', (u, i) => { bodies.push(JSON.parse(i.body)); return bodies.length === 2 ? reply({ error: 'Spoolman is down.' }, 502) : PREVIEWED(); });
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('Add is offered', $('.add__bar-btn').textContent.trim() === 'Add 1 spool');
  $('.add__bar-btn').click(); await until('the failure', () => $('.add__added, .add [data-state=bad]') && text('.add').includes('Spoolman is down.'));
  need('the bar goes back to Preview, with the cards as they were', $('.add__bar-btn').textContent.trim() === 'Preview' && text('.add__bar-text') !== 'Preview ready: 1 spool.' && $$('.add__card').length === 1);
  $('.add__bar-btn').click(); await until('the next press', () => bodies.length === 3);
  need('that press is a preview, not an Add', bodies[1].dry_run === false && bodies[2].dry_run === true);
""",
    "sealed_gross": r"""
  await waitPage(); spyAdd(); const stamp = String(Date.now());
  const card = await newFilament('Elegoo' + stamp, 'PLA Red' + stamp, 'PLA', '160');
  const toggle = $('.toggle__input', card);
  toggle.click(); typeIn(field('Weight with spool', card).querySelector('input'), '700'); toggle.click();         // opened, a weight, sealed again
  need('sealed again hides the weight', toggle.checked && field('Weight with spool', card).hidden);
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('a sealed card sends no weight', sent.length === 1 && !('gross' in sent[0].items[0]) && !text('.add__results').split(stamp).join('').includes('700'));   // the brand and name carry the stamp, whose digits may hold 700
""",
    "numbers_and_colours": r"""
  await waitPage(); spyAdd(); const stamp = String(Date.now());
  const card = await newFilament('Elegoo' + stamp, 'PLA Red' + stamp, 'PLA', '160');
  typeIn(field('Net weight', card).querySelector('input'), '1,000');
  typeIn(field('Colour', card).querySelector('input'), 'F2762EFF');
  need('1,000 is a thousand and has no error', field('Net weight', card).querySelector('.field__error').hidden && field('Colour', card).querySelector('.field__error').hidden);
  need('an 8-digit colour is shown whole', $('.add__sum', card).textContent.includes('#F2762EFF'));
  need('the summary line says 1000 g', $('.add__sum', card).textContent.includes('1000 g'));
  typeIn(field('Net weight', card).querySelector('input'), '1,5');
  need('1,5 is one and a half', $('.add__sum', card).textContent.includes('1.5 g'));
  typeIn(field('Net weight', card).querySelector('input'), '1,000');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('the Hub got net 1000 and the 8-digit colour', sent[0].items[0].net === 1000 && sent[0].items[0].color_hex === 'F2762EFF');
""",
    "draft_waiting": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add', NEW = KEY + '-new';
  if (!localStorage.getItem(KEY)) { await newFilament('Elegoo', 'PLA Red', 'PLA', '160'); await until('the draft is kept', () => localStorage.getItem(KEY)); return; }
  const before = localStorage.getItem(KEY), waiting = JSON.parse(before).items.length;
  need('the draft banner waits', text('.add__draft').includes('You have a draft from'));
  await newFilament('Extra', 'Spool', 'PLA', '160');
  await until('the new work is kept in a slot of its own', () => localStorage.getItem(NEW));
  need('the waiting draft is not written over', localStorage.getItem(KEY) === before && JSON.parse(localStorage.getItem(NEW)).items.length === 1);
  need('the badge counts both', $('.nav__item[href="#add"] .nav__badge').textContent === String(waiting + 1));
""",
    "draft_corrupt": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add';
  if (!sessionStorage.getItem('s38-corrupt')) {                         // the first pass leaves bad drafts; the next ones load the page with them
    sessionStorage.setItem('s38-corrupt', '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, items: [null, 7, 'x'] })); localStorage.setItem(KEY + '-new', 'not json');
    return;
  }
  need('the page started and says nothing of the bad drafts', $('.add__bar-text') && !$('.add__draft .banner'));
  need('the unusable second slot is dropped, the odd entries are not used', !localStorage.getItem(KEY + '-new') && !$$('.add__card').length);
""",
    "draft_partial": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add';
  if (!sessionStorage.getItem('s38-partial')) {                         // a draft of a read whose summary has no questions
    sessionStorage.setItem('s38-partial', '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, started: Date.now(), changed: Date.now(), readId: 'r-1', tag: null, note: '',
      items: [null, { vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', count: 1, net: 1000, tare: 160, density: 1.24, sealed: true, location: 'Sealed stock', hand: true, estimates: [], photos: [], _levels: 'x' }],
      found: { count: 1, photos: 1, reader: 'cloud', model: 'model-name' } }));
    return;
  }
  need('the draft is offered', text('.add__draft').includes('You have a draft from') && /1 spool\./.test(text('.add__draft')));
  button('Restore them').click(); await until('the card', () => $$('.add__card').length === 1);
  need('the summary is back, without questions', text('.group:has(.add__summary), .add').includes('What the Label Reader found') || $$('.group').some((g) => g.textContent.includes('What the Label Reader found')));
""",
    "read_retry": r"""
  await waitPage(); const reads = [];
  stub('read', (u, i) => { reads.push(i.body.getAll('photos').length); return reads.length === 1 ? reply({ error: 'The Label Reader did not answer.', read_id: null }, 502) : new Promise(() => {}); });
  await give(2); button('Read labels').click();
  await until('the failure', () => button('Try again', $('.add__read')));
  $$('.add__photo .btn--icon')[0].click();                              // a photo goes before trying again
  button('Try again', $('.add__read')).click();
  await until('the second read', () => reads.length === 2);
  need('it is a read again: the bar waits, with the photos there now', reads[1] === 1 && text('.add__bar-text') === 'Wait for the Label Reader.' && button('Reading…'));
""",
    "decimal_commas": r"""
  await waitPage(); spyAdd(); const stamp = String(Date.now());
  const card = await newFilament('Elegoo' + stamp, 'PLA Red' + stamp, 'PLA', '160');
  typeIn(field('Density', card).querySelector('input'), '1,240');
  need('in a decimal field the comma is the point: 1,240 is 1.24', field('Density', card).querySelector('.field__error').hidden);
  typeIn(field('Net weight', card).querySelector('input'), '1.000');
  need('1.000 g is flagged, not read as 1 g', !field('Net weight', card).querySelector('.field__error').hidden && field('Net weight', card).querySelector('.field__error').textContent.includes('Enter grams as a plain number, e.g. 1000.'));
  need('the bar says the same as the field', text('.add__bar-text') === 'Spool 1, Net weight: Enter grams as a plain number, e.g. 1000.');
  typeIn(field('Net weight', card).querySelector('input'), '2.500');
  need('2.500 g is flagged too, not read as 2.5 g', !field('Net weight', card).querySelector('.field__error').hidden && text('.add__bar-text').includes('Enter grams as a plain number'));
  typeIn(field('Net weight', card).querySelector('input'), '0,500');
  need('0,500 g is a half gram, not 500', $('.add__sum', card).textContent.includes('0.5 g'));
  typeIn(field('Spools', card).querySelector('input'), '1,000');
  need('a whole-number field refuses a comma, in words', !field('Spools', card).querySelector('.field__error').hidden && field('Spools', card).querySelector('.field__error').textContent.includes('Enter a whole number, 1 or more.')
    && text('.add__bar-text').startsWith('Spool 1, Spools:'));
  typeIn(field('Spools', card).querySelector('input'), '1');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('the Hub got density 1.24 and net 0.5', sent[0].items[0].density === 1.24 && sent[0].items[0].net === 0.5);
""",
    "preview_then_read": r"""
  await waitPage(); stub('add', () => PREVIEWED()); stub('read', () => reply(%(READING)s));
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  await give(2); button('Read labels').click();
  await until('the cards of the read', () => $$('.add__card').length === 3);
  need('a read that changes the cards ends the preview', !$('.add__result-row') && !text('.add').includes('Preview ready. Nothing is saved yet.') && text('.add__bar-text').includes('not previewed') && $('.add__bar-btn').textContent.trim() === 'Preview');
""" % {"READING": json.dumps(READING)},
    "undo_during_add": r"""
  await waitPage(); const g = gate(); let n = 0;
  stub('add', async () => { n++; if (n === 2) await g.wait; return n === 1 ? PREVIEWED() : ADDED(); });
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  await newFilament('Extra', 'Spool', 'PLA', '160');
  button('Remove', $$('.add__card')[1]).click();                        // a card removed; its toast offers Undo
  need('one card left, and Undo is offered', $$('.add__card').length === 1 && button('Undo', $('.toasts')));
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  $('.add__bar-btn').click(); await until('the add is under way', busy);
  button('Undo', $('.toasts')).click();                                 // too late to bring it back into the Add
  need('Undo does nothing while the Add is written', $$('.add__card').length === 1);
  g.release(); await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('the Add finished cleanly, no card is left half added', !$$('.add__card').length && n === 2);
  await until('Undo is offered again', () => button('Undo', $('.toasts')));
  button('Undo', $('.toasts')).click();
  need('and it brings the removed card back', $$('.add__card').length === 1 && $('.add__card').textContent.includes('Extra Spool'));
""",
    "restore_during_add": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add';
  if (!localStorage.getItem(KEY)) { await newFilament('Seed', 'Spool', 'PLA', '160'); await until('the draft is kept', () => localStorage.getItem(KEY)); return; }
  const g = gate(); let n = 0;
  stub('add', async () => { n++; if (n === 2) await g.wait; return n === 1 ? PREVIEWED() : ADDED(); });
  await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  $('.add__bar-btn').click(); await until('the add is under way', busy);
  const restore = button('Restore them', $('.add__draft')); need('the draft is waiting', restore);
  restore.click();                                                      // not while the Add is written
  need('Restore does nothing yet: still one card', $$('.add__card').length === 1);
  g.release(); await until('the result', () => text('.add__added').includes('Added 1 spool:'));
  need('the waiting draft is still there, whole', localStorage.getItem(KEY) && button('Restore them', $('.add__draft')) && !$$('.add__card').length);
  button('Restore them', $('.add__draft')).click(); await until('the drafted card is back', () => $$('.add__card').length >= 1);
""",
    "draft_text_in_progress": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add';
  const base = { sealed: true, location: 'Sealed stock', hand: true, match: 'new filament', estimates: [], photos: [], net: 1000, tare: 160, density: 1.24, color_hex: '', price_per_kg: '' };
  if (!sessionStorage.getItem('s38-progress')) {                        // what was being typed: a cleared Spools, a bad Spools, a null brand and material
    sessionStorage.setItem('s38-progress', '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, started: Date.now(), changed: Date.now(), note: '', readId: null, tag: null, found: null, items: [
      { ...base, vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', count: null, _text: { count: '' } },
      { ...base, vendor: 'Elegoo', name: 'PLA Blue', material: 'PLA', count: null, _text: { count: 'abc' } },
      { ...base, vendor: null, name: 'Mystery', material: null, count: 1 },
      { ...base, vendor: 'Elegoo', name: 'PLA Green', material: 'PLA', count: true }] }));
    return;
  }
  need('the draft is offered, not deleted', text('.add__draft').includes('You have a draft from') && !!localStorage.getItem(KEY));
  button('Restore them').click(); await until('four cards', () => $$('.add__card').length === 4);
  const [one, two, three, four] = $$('.add__card');
  need('a cleared Spools stays cleared and is checked at Preview', field('Spools', one).querySelector('input').value === '' && one.textContent.includes('Needs: Spools'));
  need('an unparsable Spools stays as typed', field('Spools', two).querySelector('input').value === 'abc');
  need('a null brand and material are empty fields', field('Brand', three).querySelector('input').value === '' && field('Material', three).querySelector('input').value === '' && three.textContent.includes('Needs: Brand, Material'));
  need('a count of true is not shown as "true"', field('Spools', four).querySelector('input').value === '');
  need('the bar names the first spool', text('.add__bar-text').startsWith('3 spools need fields. Spool 1 is first.'));
""",
    "draft_number_text": r"""
  await waitPage(); spyAdd(); const KEY = 'spoolwarden.draft.add';
  const base = { vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', sealed: true, location: 'Sealed stock', hand: true, match: 'new filament', estimates: [], photos: [], color_hex: '', price_per_kg: '' };
  if (!sessionStorage.getItem('s38-numtext')) {                         // numbers kept as text, and a draft whose Spools are all cleared
    sessionStorage.setItem('s38-numtext', '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, started: Date.now(), changed: Date.now(), note: '', readId: null, tag: null, found: null, items: [
      { ...base, count: '3', net: '1000', tare: '160', density: '1,24' },
      { ...base, name: 'PLA Blue', count: null, _text: { count: '' }, net: 1000, tare: 160, density: 1.24 }] }));
    return;
  }
  need('the banner counts the spools of the cards that have a count (3, then 4 once restored and saved)', /You have a draft from .*: [1-9]\d* spools\./.test(text('.add__draft')));
  button('Restore them').click(); await until('two cards', () => $$('.add__card').length === 2);
  const one = $$('.add__card')[0];
  need('the text numbers are numbers on the card', field('Spools', one).querySelector('input').value === '3' && field('Density', one).querySelector('input').value === '1,24');
  typeIn(field('Spools', $$('.add__card')[1]).querySelector('input'), '1');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row') || $('.add__card .field__error:not([hidden])'));
  need('the Hub got the numbers the card shows', sent.length === 1 && sent[0].items[0].count === 3 && sent[0].items[0].net === 1000 && sent[0].items[0].tare === 160 && sent[0].items[0].density === 1.24);
""",
    "draft_no_counts": r"""
  await waitPage(); const KEY = 'spoolwarden.draft.add';
  if (!sessionStorage.getItem('s38-nocount')) {                         // a draft whose only card has no count
    sessionStorage.setItem('s38-nocount', '1');
    localStorage.setItem(KEY, JSON.stringify({ v: 1, started: Date.now(), changed: Date.now(), note: '', readId: null, tag: null, found: null, items: [
      { vendor: 'Elegoo', name: 'PLA Red', material: 'PLA', sealed: true, location: 'Sealed stock', hand: true, estimates: [], photos: [], count: null, _text: { count: '' }, net: 1000, tare: 160, density: 1.24 }] }));
    return;
  }
  need('the banner says 1 spool, not 0', /: 1 spool\./.test(text('.add__draft')) && !text('.add__draft').includes('0 spool'));
  need('the Add destination shows the badge', $('.nav__item[href="#add"] .nav__badge').textContent === '1');
""",
    "storage_places": r"""
  await waitPage();
  const card = await newFilament('', '', '');
  const sel = () => field('Location', card).querySelector('select'), labels = () => $$('option', sel()).map((o) => o.textContent);
  await until('the Hub\'s own list shows how full each place is', () => labels().some((l) => l.includes(' · ')));    // the list comes from the startup fetch, which the page's load does not wait for
  stub('storage', () => reply({ error: 'not found' }, 404)); await refreshStorage();
  need('a Hub with no storage list shows the plain names', labels().length > 1 && labels()[0].startsWith('Automatic') && !labels().some((l) => l.includes(' \u00b7 ')));
  const STORE = { locations: [
    { id: 'loc-1', name: 'Sealed stock', type: 'bulk', limit: null, count: null, used: 30, free: null, fill: 'none', materials: [], overflow: false, default_overflow: false, sealed: true, position: 1 },
    { id: 'loc-2', name: 'Rack 1', type: 'bulk', limit: 20, count: null, used: 18, free: 2, fill: 'materials', materials: ['PLA'], overflow: false, default_overflow: false, sealed: false, position: 2 },
    { id: 'loc-3', name: 'Rack 2', type: 'bulk', limit: 20, count: null, used: 20, free: 0, fill: 'materials', materials: ['PLA'], overflow: false, default_overflow: false, sealed: false, position: 3 },
    { id: 'loc-4', name: 'Storage box', type: 'containers', prefix: 'Storage box ', containers: Array.from({ length: 12 }, (_, i) => ({ name: 'Storage box ' + String(i + 1).padStart(2, '0'), number: i + 1, taken: true })), limit: null, count: 12, used: 12, free: 0, fill: 'any', materials: [], overflow: false, default_overflow: false, sealed: false, position: 4 },
    { id: 'loc-5', name: 'Dry box', type: 'containers', prefix: 'Dry bin ', containers: [{ name: 'Dry bin 1', number: 1, taken: true }, { name: 'Dry bin 2', number: 2, taken: false }, { name: 'Dry bin 3', number: 3, taken: false }, { name: 'Dry bin 4', number: 4, taken: false }], limit: null, count: 4, used: 1, free: 3, fill: 'none', materials: [], overflow: false, default_overflow: false, sealed: false, position: 5 },
    { id: 'loc-6', name: 'Overflow', type: 'bulk', limit: 5, count: null, used: 9, free: 0, fill: 'none', materials: [], overflow: true, default_overflow: true, sealed: false, position: 6 }],
    order_by_material: [{ material: 'PLA', locations: ['Rack 1', 'Rack 2', 'Overflow'] }], everything_else: ['Storage box', 'Overflow'] };
  stub('storage', () => reply(STORE)); await refreshStorage();
  need('every place in fill order, with how full it is', JSON.stringify(labels().slice(1)) === JSON.stringify(['Sealed stock \u00b7 30 spools', 'Rack 1 \u00b7 18 of 20', 'Rack 2 \u00b7 Full',
    'Storage box \u00b7 Full', 'Dry box \u00b7 3 free', 'Overflow \u00b7 Full']) && labels()[0].startsWith('Automatic'));
  typeIn(sel(), 'Dry box');
  need('a container set is one entry and can be chosen', sel().value === 'Dry box' && $$('option', sel()).filter((o) => o.value.startsWith('Dry box')).length === 1);
  need('a full place stays choosable', !$$('option', sel()).find((o) => o.value === 'Rack 2').disabled);
  await refreshStorage(); need('a new answer keeps the choice', sel().value === 'Dry box');
  const here = placeEntries().find((e) => e.value === 'Dry box').here;
  need('a container of a prefixed set counts as the set, by the names the Hub lists and no name built here', here('Dry bin 1') && here('Dry bin 3') && here('Dry box') && !here('Dry box 1') && !here('Dry bin 5') && !here('Dry bin 01'));
  stub('storage', () => reply({ locations: STORE.locations.map((l) => ({ ...l, used: null, free: null, containers: l.containers && l.containers.map((c) => ({ ...c, taken: null })) })), counts_unavailable: true })); await refreshStorage();
  need('counts the Hub could not get are said as unknown, never as 0 or Full', labels().length === 7 && labels().slice(1).every((l) => l.endsWith(' · ' + SW.t('common_unknown'))) && sel().value === 'Dry box');
""",
    "storage_auto_line": r"""
  await waitPage();
  let why = 'material';
  stub('add', () => reply({ exit_code: 0, output: 'Would add 1 spool', dry: true, items: [{ index: 0, vendor: 'Elegoo', name: 'PLA Red', filament: 'new', filament_id: null, new_vendor: false, spools: 1, spool_ids: [], location: 'Rack 2',
    placements: [{ location: 'Rack 2', spools: 1, placed_by: why }], opened: true, remaining_g: 1000, problems: [] }] }));
  const card = await newFilament('Elegoo', 'PLA Red', 'PLA', '160');
  const sel = field('Location', card).querySelector('select'), note = () => field('Location', card).querySelector('.field__hint').textContent;
  $('.toggle__input', card).click();
  need('a blank Location is just Automatic', sel.value === '' && $$('option', sel)[0].textContent === 'Automatic' && note() === '');
  $('.add__bar-btn').click(); await until('the preview', () => $('.add__result-row'));
  need('the preview says where it goes and why', note() === 'Rack 2 (the first place for PLA with room)');
  typeIn(sel, 'Rack 1'); need('choosing a place takes the line away', note() === '');
  typeIn(sel, ''); why = 'overflow_none'; typeIn(field('Name', card).querySelector('input'), 'PLA Blue');
  $('.add__bar-btn').click(); await until('the second preview', () => note() !== '');
  need('a material no place takes says so', note() === 'Rack 2 (no place takes PLA automatically)');
""",
    "card_fields": r"""
  await waitPage(); const card = await newFilament('', '', '');
  need('six groups', $$('.add__legend', card).map((l) => l.textContent).join('|') === 'Identity|Amount|State|Print settings|Storage|Other');
  typeIn(field('Brand', card).querySelector('input'), 'Polymaker');
  need('a known brand fills the empty spool weight from the vendor list', await until('the vendor list', () => field('Empty spool weight', card).querySelector('input').value === '200', 4000) && field('Empty spool weight', card).textContent.includes('Filled in from the brand list'));
  typeIn(field('Material', card).querySelector('input'), 'PETG');
  need('a known material fills the density', field('Density', card).querySelector('input').value === '1.27' && field('Density', card).textContent.includes('Typical for PETG'));
  typeIn(field('Name', card).querySelector('input'), 'PETG HF Orange');
  typeIn(field('Colour', card).querySelector('input'), 'F2762E');
  need('the swatch follows the colour', getComputedStyle($('.add__colour-tools .swatch', card)).getPropertyValue('--swatch').trim().toLowerCase() === '#f2762e');
  typeIn(field('Net weight', card).querySelector('input'), '0');
  need('the bar names the grams', text('.add__bar-text') === 'Spool 1: enter grams above 0 for Net weight.');
  typeIn(field('Net weight', card).querySelector('input'), '1000');
  typeIn(field('Colour', card).querySelector('input'), 'F2762');
  need('a colour that is not 6 digits is refused in words', field('Colour', card).querySelector('.field__error').textContent.includes('Enter a colour as 6 hex digits, e.g. #2B2B2E.'));
  typeIn(field('Colour', card).querySelector('input'), '#F2762E');
  const sealed = $('.toggle__input', card);
  need('sealed is on and the weight is hidden', sealed.checked && field('Weight with spool', card).hidden);
  sealed.click();
  need('opened shows the weight and Location goes to Automatic', !field('Weight with spool', card).hidden && field('Location', card).querySelector('select').value === '' && text('.add__sum').includes('Opened'));
  typeIn(field('Spools', card).querySelector('input'), '2');
  need('with two spools the weight is not used', field('Weight with spool', card).querySelector('input').readOnly && field('Weight with spool', card).textContent.includes('Only used for one opened spool.') && card.textContent.includes('x2'));
""",
}


def _states(url: str, name: str, *extra: str) -> dict:
    """Run the state's script, then audit that state: no finding of the page (the other screens' hidden markup is allowed by
    the run's allow-list, which counts for six views, so only the findings are read, not the counts)."""
    run = _run("--url", url, "--views", "#add", "--allow", str(ALLOW), "--ready", "(async () => {" + PRELUDE + READY[name] + "})()", *extra)
    assert run.returncode in (0, 1), run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert not out.get("report"), name + ": " + json.dumps(out["report"], indent=1)
    return out


MULTI_PASS = ("draft", "draft_restored", "draft_discard", "draft_waiting", "draft_corrupt", "draft_partial", "restore_during_add", "draft_text_in_progress", "draft_number_text", "draft_no_counts",
              "save_lost_reload", "save_lost_unrestored", "save_offered_elsewhere", "save_offered_then_done")  # the states that load the page more than once


@pytest.mark.parametrize("name", [n for n in READY if n not in MULTI_PASS])
def test_add_spools_state_passes_the_audit(served_add, name):
    out = _states(served_add, name)
    assert out["views"] == 4


@pytest.mark.parametrize("name", MULTI_PASS)
def test_add_spools_draft_states_pass_the_audit(served_add, name):
    """The first pass of the run keeps a draft in the browser's storage; the next three load the page with it."""
    assert _states(served_add, name)["views"] == 4


def test_a_brand_typed_before_the_vendor_list_arrives_still_gets_its_empty_spool_weight(served_add, monkeypatch):
    """The list of brands is asked for when the page loads; a brand typed first is filled in when the list comes (here it takes 2 s)."""
    import time
    from spoolwarden import inventory
    real = inventory.vendors

    def slow(sm):
        time.sleep(2)
        return real(sm)
    monkeypatch.setattr(inventory, "vendors", slow)
    out = _states(served_add, "card_fields", "--widths", "1280", "--schemes", "light")
    assert out["views"] == 1


def test_add_spools_with_the_label_reader_off_says_so_and_leads_with_by_hand(served_off):
    ready = """(async () => {""" + PRELUDE + r"""
  await waitPage();
  need('By hand comes first', $('.add__inputs').firstElementChild.querySelector('.add__search'));
  need('the photo group is one line', text('.add__inputs').includes('The Label Reader is switched off. Add the spool by hand, or switch it on in Features on the Hub page.') && !button('Take photo'));
  await search('pla'); $('.add__row').click();
  need('by hand still works', $$('.add__card').length === 1);
})()"""
    run = _run("--url", served_off, "--views", "#add", "--allow", str(ALLOW), "--ready", ready)
    assert run.returncode in (0, 1), run.stdout + run.stderr
    assert not json.loads(run.stdout).get("report"), run.stdout


# ---- the runner's own checks fire: a probe page with a wide view, a view that does not open, a page error ----

PROBE = """<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'><title>Probe</title>
<header>Probe</header><nav aria-label=Sections><a href='#home'>Home</a></nav><main><h1>Probe</h1>
<div id=box>text</div></main>
<script>
const box = document.getElementById('box');
function route() {
  const v = location.hash;
  if (v === '#gone') { location.replace('#home'); return; }
  box.className = v === '#wide' ? 'wide' : '';
  box.textContent = v === '#wide' ? 'wide' : 'text';
  document.title = 'Probe ' + v;
  if (v === '#boom') setTimeout(() => { throw new Error('probe error'); }, 0);
}
addEventListener('hashchange', route); route();
if (location.search.includes('loadboom')) throw new Error('load error');
</script><style>.wide { width: 900px; }</style></html>"""


@pytest.fixture
def probe():
    from starlette.responses import HTMLResponse
    from starlette.routing import Route
    running = serving.start(Starlette(routes=[Route("/probe", lambda request: HTMLResponse(PROBE))]))
    try:
        yield running.url + "/probe"
    finally:
        running.stop()


def test_the_runner_catches_sideways_scroll_a_view_that_did_not_open_and_page_errors(probe):
    run = _run("--url", probe, "--views", "#home,#wide,#gone,#boom", "--widths", "320", "--schemes", "light")
    assert run.returncode == 1, run.stdout + run.stderr
    found = {(r["view"], f["check"]) for r in json.loads(run.stdout)["report"] for f in r["findings"]}
    assert ("#wide", "sideways scroll") in found and ("#home", "sideways scroll") not in found
    assert ("#gone", "view did not open") in found and ("#home", "view did not open") not in found
    assert ("#boom", "page error") in found and ("#home", "page error") not in found


def test_an_allow_list_count_that_does_not_match_fails(probe, tmp_path):
    allow = tmp_path / "allow.txt"
    allow.write_text("view did not open | page | 2 | rebuilt by S3.99\n", encoding="utf-8")
    run = _run("--url", probe, "--views", "#home,#gone", "--widths", "320", "--schemes", "light", "--allow", str(allow))
    assert run.returncode == 1 and "allowed 2, found 1" in run.stdout, run.stdout + run.stderr


def test_an_error_thrown_while_the_page_loads_is_reported_against_the_first_view(probe):
    run = _run("--url", probe + "?loadboom", "--views", "#home,#wide", "--widths", "320", "--schemes", "light")
    assert run.returncode == 1, run.stdout + run.stderr
    found = {(r["view"], f["check"]) for r in json.loads(run.stdout)["report"] for f in r["findings"]}
    assert ("#home", "page error") in found and ("#wide", "page error") not in found, found


def test_an_allow_list_line_with_a_view_covers_that_view_only(probe, tmp_path):
    args = ("--url", probe, "--views", "#home,#gone", "--widths", "320", "--schemes", "light", "--allow")
    right, wrong = tmp_path / "right.txt", tmp_path / "wrong.txt"
    right.write_text("# a comment\n#gone | view did not open | page | 1 | rebuilt by S3.99\n", encoding="utf-8")
    wrong.write_text("#home | view did not open | page | 1 | rebuilt by S3.99\n", encoding="utf-8")
    assert _run(*args, str(right)).returncode == 0
    run = _run(*args, str(wrong))
    assert run.returncode == 1 and "#home | view did not open | page: allowed 1, found 0" in run.stdout, run.stdout + run.stderr
    assert ("#gone", "view did not open") in {(r["view"], f["check"]) for r in json.loads(run.stdout)["report"] for f in r["findings"]}


# ---- Spools (step S3.10): every state of the design, web app, driven in the page and audited ----------------------------------------
# The Hub is the real one on a fake Spoolman (find, spool read, weight, move, mark empty). What needs a tag on a reader, or a
# printer, is answered by the state's script (the page's fetch is stood in for `tag`, `open`, `printers/...`). A state script
# throws when the page is not in the state it names, then the runner audits that state at 1280 px and 320 px, light and dark.

SP_SEALED_STATE = ("Sealed stock", "Rack 1", "Sealed stock", "Rack 1")      # where the four filaments' spools are (index 0 and 2 sealed)


class SpoolsHub:
    def __init__(self, url, ids):
        self.url, self.ids = url, ids


def _spools_hub(tmp_path, monkeypatch, spoolman_url, printers=False, bulk=0):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    mods = {n: False for n in modules.MODES["server"]}
    mods.update(web=True, ai_intake=True, presets=True, printers=printers)
    config.save({"placement": RULES, "modules": mods, "server_name": "Workshop hub", "web": {"lan": ["127.0.0.0/8"]}})
    api = spoolman_url + "/api/v1"
    ids = []
    with httpx.Client() as c:
        vendors = {}

        def filament(vendor, name, material, colour):
            if vendor not in vendors:
                vendors[vendor] = c.post(api + "/vendor", json={"name": vendor, "empty_spool_weight": 200}).json()["id"]
            return c.post(api + "/filament", json={"vendor_id": vendors[vendor], "name": name, "material": material, "color_hex": colour,
                                                   "density": 1.24, "diameter": 1.75, "weight": 1000, "spool_weight": 200}).json()["id"]
        for i, (vendor, name, material, colour) in enumerate(FILAMENTS):
            sealed = i % 2 == 0
            ids.append(c.post(api + "/spool", json={"filament_id": filament(vendor, name, material, colour), "location": SP_SEALED_STATE[i],
                                                    "remaining_weight": 1000 - 150 * i,
                                                    "comment": inventory.SEALED_COMMENT if sealed else None}).json()["id"])
        if bulk:
            fid = filament("Elegoo", "PLA Silver", "PLA", "C0C0C0")
            for _ in range(bulk):
                c.post(api + "/spool", json={"filament_id": fid, "location": "Sealed stock", "remaining_weight": 1000, "comment": inventory.SEALED_COMMENT})
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    app = Starlette(routes=IntakeApp(mcp_tools.Tools(sm), public_url=None, lan_cidrs=["127.0.0.0/8"], push=False).routes())

    class HttpsOrigin:
        """The web app answers a change only from its own https address, and this test's server is plain http: the Origin the browser
        sends is written as https here (shipped code is untouched), so Preview, Link and the edits can run in the page."""
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                scope["headers"] = [(k, b"https://" + v[len(b"http://"):] if k == b"origin" and v.startswith(b"http://") else v) for k, v in scope["headers"]]
            await app(scope, receive, send)
    running = serving.start(HttpsOrigin())
    try:
        yield SpoolsHub(running.url + "/intake", ids)
    finally:
        running.stop()


@pytest.fixture
def spools_hub(tmp_path, monkeypatch, spoolman_url):
    yield from _spools_hub(tmp_path, monkeypatch, spoolman_url)


@pytest.fixture
def spools_hub_printers(tmp_path, monkeypatch, spoolman_url):
    yield from _spools_hub(tmp_path, monkeypatch, spoolman_url, printers=True)


SP_BULK = 55


@pytest.fixture
def spools_hub_paged(tmp_path, monkeypatch, spoolman_url):
    yield from _spools_hub(tmp_path, monkeypatch, spoolman_url, bulk=SP_BULK)


SP_PRELUDE = r"""
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (what, fn, ms = 10000) => { const t0 = Date.now(); for (;;) { const v = fn(); if (v) return v; if (Date.now() - t0 > ms) throw new Error('Spools: ' + what); await sleep(50); } };
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const text = (s, r = document) => ($(s, r) ? $(s, r).textContent.replace(/\s+/g, ' ').trim() : '');
const need = (what, ok) => { if (!ok) throw new Error('Spools: ' + what); };
const typeIn = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); };
const reply = (body, status = 200) => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
const stub = (re, answer) => { const real = window.fetch.bind(window); window.fetch = (u, i) => (re.test(String(u).split('/api/')[1] || '') ? answer(u, i || {}) : real(u, i)); };
const fetchReal = window.fetch.bind(window);
const stubPost = (re, answer) => { const real = window.fetch.bind(window); window.fetch = (u, i) => (re.test(String(u).split('/api/')[1] || '') && (i || {}).method === 'POST' ? answer(u, i) : real(u, i)); };
const spy = (re, log) => { const real = window.fetch.bind(window); window.fetch = (u, i) => { if (re.test(String(u).split('/api/')[1] || '') && (i || {}).method === 'POST') log.push(JSON.parse(i.body)); return real(u, i); }; };
const repoll = () => document.dispatchEvent(new Event('visibilitychange'));       // the page polls the tag at once when it is shown again
const button = (label, root = document) => $$('button', root).find((b) => b.textContent.trim() === label && !b.closest('.hidden'));   // not another screen's, hidden
const field = (label, root = document) => $$('.field', root).find((f) => f.querySelector('.field__label').firstChild.textContent.trim() === label);
const reason = (b) => { const id = b.getAttribute('aria-describedby'); return b.getAttribute('aria-disabled') === 'true' && id && document.getElementById(id) ? document.getElementById(id).textContent : null; };
const TAG = (o) => Object.assign({ nfc_id: '04:77:90:E1', read_at: 1700000000, age_seconds: 12, reader: 'station', scale: null,
  text: 'last tag: 04:77:90:E1  12 s ago on the station reader\n  not linked to any spool yet (a new tag): ready to link' }, o);
// repoll again and again: a poll already out (the first one, or the 3 s timer) makes repoll do nothing, and its answer is the old one
const tap = async (o) => { stub(/^tag$/, () => reply(TAG(o))); await until('the tag is shown', () => { repoll(); return text('.spools__tagid') === TAG(o).nfc_id && text('.spools__age') !== ''; }); };
const waitPage = () => until('the page did not draw', () => $('.spools__results .spools__row, .spools__none') && !document.querySelector('[aria-busy="true"]:not(button)'));
const search = () => $('.spools__search .field__control');
const sheetOpen = () => until('the sheet', () => $('dialog[open].sheet'));
// the summary is drawn from the list row at once; the spool's own read comes after it, and until then Preview and Link
// are held with "Loading Spool N…", so a press before it lands does nothing (seen in CI under load)
const sheetReady = async () => { const d = await sheetOpen(); await until('the summary', () => $('.spools__sum-text') && !$('.spools__sum .skeleton'));
  await until('the spool read', () => !/^Loading /.test((button('Preview') && reason(button('Preview'))) || '')); return d; };
const out = (s) => $$('.spools__sheet .result').find((r) => r.textContent.includes(s));
const FRESH = () => localStorage.removeItem('spoolwarden.sealedOnly');
"""

# the stubs every inventory audit state starts with (the Hub inventory routes, as the Hub answers them)
INV_STATE = r"""
const CLIENTS = { clients: [{ name: 'Print farm tool', role: 'read' }, { name: 'Slicer helper', role: 'read-write' }, { name: '', role: 'read' }, { name: 'Odd', role: 'admin' }], count: 4, console_path: '#inventory/api-clients' };
const INV = { empty: __EMPTY__, demo: false, report: { counts: { vendors: 2, filaments: 3, spools: 4 }, notes: [] }, printers_pending: [], old_data: [], listener: { on: false }, fail_closed: null,
  console: { screens: { import: '#inventory/import', restore: '#backup/restore', report: '#inventory/report', old_data: '#inventory/old-data', klipper: '#inventory/klipper',
  fields: '#inventory/fields', currency: '#inventory/currency', vendors: '#inventory/vendors' } } };
stub(/^inventory\/state$/, () => reply(INV));
stub(/^inventory\/fields\//, () => reply([{ key: 'colour_note', name: 'Colour note', field_type: 'text', order: 1 }]));
stub(/^inventory\/currency$/, () => reply({ currency: 'EUR' }));
stub(/^inventory\/api-clients$/, () => reply(CLIENTS));
stub(/^vendors$/, () => reply({ vendors: [{ id: 1, name: 'Acme' }] }));
stub(/^filaments\?/, () => reply({ filaments: [{ id: 5, vendor: 'Acme', name: 'Unused', spools: 0 }] }));
"""

SP_INVENTORY = {   # the audit states for the inventory screens of the web app (first run, the Settings group)
    "inventory_first_run": INV_STATE.replace("__EMPTY__", "true") + r"""
  await waitPage();
  tabs.spools.enter();
  await until('the first-run box', () => $('.spools__firstrun') && !$('.spools__firstrun').hidden && $('.spools__firstrun [data-action="handoff-start"]'));
  need('the first-run box offers adding a spool and the sample data, and no import (that is in the console)', !!$('.spools__firstrun [data-action="add-first-spool"]') && !$('.spools__firstrun [data-action="handoff-import"]'));
""",
    "inventory_settings": INV_STATE.replace("__EMPTY__", "false") + r"""
  await waitPage();
  const src = [...document.querySelectorAll('script[type=module]')].map((x) => x.src).find((u) => /app\.js/.test(u));
  const mod = await import(new URL('app-inventory.js', src).href);      // the group is built when the page loads: build it again over the stubs
  $('main').append(mod.inventoryGroup());
  await until('the Inventory group', () => $('.inventory [data-action="vendor-save"]') && $('.inventory [data-action="handoff-fields"]'));
  for (const a of ['handoff-currency', 'handoff-vendors', 'handoff-import', 'handoff-report'])
    need('the Inventory group has ' + a, !!$('.inventory [data-action="' + a + '"]'));
  need('no first-run card when the inventory has spools', !$('.inventory .inventory__first'));
  for (const a of ['field-save', 'field-add', 'currency-save', 'vendor-delete', 'filament-delete', 'demo-start'])     // admin-only: hand-offs, never in the web app
    need('the Inventory group has no ' + a, !$('.inventory [data-action="' + a + '"]'));
""",
    "inventory_api_clients": INV_STATE.replace("__EMPTY__", "false") + r"""
  await waitPage();
  const src = [...document.querySelectorAll('script[type=module]')].map((x) => x.src).find((u) => /app\.js/.test(u));
  const mod = await import(new URL('app-inventory.js', src).href);
  $('main').append(mod.inventoryGroup());
  await until('the API clients list', () => $('.inventory__api-clients li'));
  const rows = $$('.inventory__api-clients li').map((r) => r.textContent);
  need('each client shows name and role, an empty name shows a dash, an unknown role is dropped', rows.length === 3 && rows[0] === 'Print farm tool · Read only' && rows[1] === 'Slicer helper · Read and write' && rows[2] === '— · Read only');
  need('no address is rendered', !/\d+\.\d+\.\d+\.\d+/.test($('.inventory__api-clients-body').textContent));
  need('the heading shows the count', $('.inventory__api-clients h2').textContent === 'API clients (4)');
  need('the printer rule is shown', $('.inventory__api-clients').textContent.includes('A network entry never lets a registered printer write; a printer gets full write only through a read-write entry for its exact address.'));
  need('the no-credentials sentence is shown', $('.inventory__api-clients').textContent.includes('These tools send no credentials, so this address list is the access control.'));
  const open = $('.inventory__api-clients [data-action="handoff-api_clients"]');
  need('the hand-off opens the console screen the Hub names', !!open && open.getAttribute('href').endsWith('#inventory/api-clients'));
  need('no add, remove or role control (the list is changed in the console)', !$('.inventory__api-clients input, .inventory__api-clients select, .inventory__api-clients button'));
""",
    "inventory_api_clients_empty": INV_STATE.replace("__EMPTY__", "false") + r"""
  await waitPage();
  stub(/^inventory\/api-clients$/, () => reply({ clients: [], console_path: '#inventory/api-clients' }));
  const src = [...document.querySelectorAll('script[type=module]')].map((x) => x.src).find((u) => /app\.js/.test(u));
  const mod = await import(new URL('app-inventory.js', src).href);
  $('main').append(mod.inventoryGroup());
  await until('the empty line', () => $('.inventory__api-clients [data-empty="api-clients"]'));
  need('an empty list says so and that the console changes it', $('.inventory__api-clients [data-empty]').textContent === 'No other tools are listed. The list is changed in the Hub console.' && !$('.inventory__api-clients li'));
  need('the hand-off is still there', !!$('.inventory__api-clients [data-action="handoff-api_clients"]'));
""",
    "inventory_security": INV_STATE.replace("__EMPTY__", "false") + r"""
  await waitPage();
  const row = (id, kind, state, value) => ({ id, group: 'reach', kind, label: 'settings_security_' + id + '_label', explain: 'settings_security_' + id + '_explain', state, value });
  stub(/^security$/, () => reply({ console_path: '#settings/security', rows: [
    row('push', 'bool', 'ok', true), row('public_changes', 'bool', 'ok', false), row('lan', 'list', 'ok', { count: 2 }),
    row('passphrase', 'action', 'ok', { set: false }), row('update_schedule', 'choice', 'ok', 'weekly'),
    row('hosts', 'list', 'unknown'), row('trusted', 'bool', 'governed'),
    row('mdns', 'dial', 'ok', 1), row('private_only', 'bool', 'later', true)] }));
  const src = [...document.querySelectorAll('script[type=module]')].map((x) => x.src).find((u) => /app\.js/.test(u));
  const mod = await import(new URL('app-security.js', src).href);
  $('main').append(mod.securityGroup());
  await until('the Security rows', () => $('.security [data-setting]'));
  const got = Object.fromEntries($$('.security [data-setting]').map((r) => [r.dataset.setting, r.firstChild.textContent.split(' · ')[1]]));
  need('each row says its state, an unknown kind or state is left out', JSON.stringify(got) === JSON.stringify({ push: 'On', public_changes: 'Off', lan: '2', passphrase: 'Not set', update_schedule: 'Every week', hosts: 'Not known', trusted: 'Set by Enterprise policy' }));
  need('nothing can be switched or typed', !$('.security input, .security select, .security button, .security [role="switch"]'));
""",
    "inventory_security_absent": INV_STATE.replace("__EMPTY__", "false") + r"""
  await waitPage();
  const src = [...document.querySelectorAll('script[type=module]')].map((x) => x.src).find((u) => /app\.js/.test(u));
  const mod = await import(new URL('app-security.js', src).href);
  for (const status of [404, 403]) {
    stub(/^security$/, () => reply({ error: status === 403 ? 'home_only' : 'not_found' }, status));
    const group = mod.securityGroup();
    $('main').append(group);
    await until('no group on ' + status, () => group.hidden);
  }
""",
}
SP_READY = {   # the Spools page states that run once the page has drawn (each is a script and the audit pass it gets)
    **SP_INVENTORY,
    "running_low": r"""
  await waitPage();
  need('no chip while the Hub has no list', !$$('.spools__low:not([data-action="checked-out"])').some((b) => !b.classList.contains('hidden')));
  stub(/^spools\/low$/, () => reply({ threshold_g: 150, spools: [
    { id: 11, filament: 'Elegoo PLA Red', material: 'PLA', color: 'C0392B', remaining_g: 80, location: 'Rack 1', in_stock: 2, last_one: false },
    { id: 12, filament: 'Bambu Lab PETG Orange', material: 'PETG', color: 'F2762E', remaining_g: 140, location: 'Dry bin 1', in_stock: 0, last_one: true }] }));
  tabs.spools.enter();
  const chip = await until('the chip', () => button('Running low (2)'));
  need('the chip is off', chip.getAttribute('aria-pressed') === 'false' && !search().closest('.hidden'));
  chip.click();
  await until('the rows', () => $$('.spools__row').length === 2 && text('.spools__row-text').includes('Elegoo PLA Red'));
  const rows = $$('.spools__row').map((r) => r.textContent.replace(/\s+/g, ' '));
  need('the first row: filament, spool, place, grams, others', /Elegoo PLA Red/.test(rows[0]) && /Spool 11/.test(rows[0]) && /Rack 1 · 80 g left · 2 more in stock/.test(rows[0]));
  need('the last one is marked and has no stock line', /Last one/.test(rows[1]) && !/more in stock/.test(rows[1]) && /140 g left/.test(rows[1]) && !!$('.spools__last'));
  need('the chip is on, Sealed only is out of the way', chip.getAttribute('aria-pressed') === 'true' && $('.spools .check').closest('.hidden') && !search().closest('.hidden'));
  stub(/^find\?/, (u, i) => sleep(700).then(() => fetchReal(u, i)));      // the search the chip asks for when off answers after the filter is on again (seen under load)
  chip.click();
  await until('Sealed only is back', () => !$('.spools .check').closest('.hidden') && chip.getAttribute('aria-pressed') === 'false');
  const low2 = [{ id: 11, filament: 'Elegoo PLA Red', material: 'PLA', color: 'C0392B', remaining_g: 80, location: 'Rack 1', in_stock: 2, last_one: false }, { id: 12, filament: 'Bambu Lab PETG Orange', material: 'PETG', color: 'F2762E', remaining_g: 140, location: 'Dry bin 1', in_stock: 0, last_one: true }];
  stub(/^spools\/low$/, () => new Promise((r) => setTimeout(r, 700)).then(() => reply({ threshold_g: 150, spools: low2 })));      // an older question whose answer comes last
  location.hash = '#spools/low';
  await until('the address turns the filter on', () => $$('.spools__row').length === 2 && chip.getAttribute('aria-pressed') === 'true');
  stub(/^spools\/low$/, () => reply({ threshold_g: 150, spools: [] }));
  chip.click(); chip.click();
  await until('nothing low', () => text('.spools__none') === 'Nothing is running low.');
  await sleep(1000);
  need('the older answer does not bring the rows back', text('.spools__none') === 'Nothing is running low.' && $$('.spools__row').length === 0);
  need('the chip stays while the filter is on', chip.getAttribute('aria-pressed') === 'true');
""",
    "list": r"""
  await waitPage();
  need('the intro', text('.spools .row > p').startsWith("Tap the spool's tag on a reader"));
  need('the Last tag group says no tag yet', $$('.group__title').some((t) => t.textContent === 'Last tag') && text('.spools__tag').includes('No tag read yet: tap one on a reader.'));
  need('the search label is for screen readers', $('.spools__search .field__label').classList.contains('sr') && text('.spools__search .field__label') === 'Find a spool'
    && search().getAttribute('placeholder') === 'Brand, colour, material');
  need('Sealed only is off', !$('.spools .check__input').checked && text('.spools .check__label') === 'Sealed only');
  need('all four spools, one filament group each', $$('.spools__row').length === 4 && $$('.spools__fil-name').length === 4);
  need('a row says spool, place, weight and Sealed', /^Spool \d+/.test(text('.spools__row b')) && $$('.spools__row-text').some((e) => /Sealed stock · \d+ g · Sealed/.test(e.textContent.replace(/\s+/g, ' '))));
  need('a swatch and a chevron in a row', $('.spools__row .swatch') && $('.spools__row .spools__chevron'));
  need('the filament line has material and number', /^[A-Z]+ · F\d+$/.test(text('.spools__fil-meta')));
  need('one h1', $$('h1').length === 1);
""",
    "tag_fresh": r"""
  await waitPage(); await tap({ scale: { grams: 1212, age_seconds: 8 } });
  const t = text('.spools__tag');
  for (const part of ['04:77:90:E1', '12 s ago', 'Weigh Station', 'scale 1212 g', 'last tag: 04:77:90:E1']) need('the tag says "' + part + '"', t.includes(part));
  need('the id is in the mono face', $('.spools__tagid').classList.contains('mono'));
  await tap({ reader: 'reader', read_at: 1700000100, age_seconds: 180, scale: null });
  await until('the later tap', () => text('.spools__tag').includes('3 min ago'));
  need('a later tap on the Tag Reader, 3 min old', text('.spools__tag').includes('3 min ago') && text('.spools__tag').includes('Tag Reader') && !text('.spools__tag').includes('scale'));
""",
    "tag_stale": r"""
  await waitPage(); await tap({});
  stub(/^tag$/, () => Promise.reject(new TypeError('offline')));
  repoll();
  await until('the line', () => /Last update .*: the Hub did not answer\./.test(text('.spools .group__body > .result[data-state=warn]')));
  need('the last tag stays', text('.spools__tagid') === '04:77:90:E1');
""",
    "search_results": r"""
  await waitPage(); typeIn(search(), 'pla');
  await until('opened spools too', () => $$('.spools__row').length === 2 && $$('.spools__fil').length === 2);
  const second = $$('.spools__row')[1].textContent.replace(/\s+/g, ' ');
  need('an opened row has its place and weight, no Sealed word', /Rack 1 · \d+ g/.test(second) && !second.includes('Sealed'));
  $('.spools .check__input').click();
  await until('the sealed PLA only', () => $$('.spools__row').length === 1 && text('.spools__fil-name').includes('Polymaker'));
  need('Sealed only is remembered', localStorage.getItem('spoolwarden.sealedOnly') === '1');
  FRESH();
""",
    "search_empty": r"""
  await waitPage(); typeIn(search(), 'zzzz');
  await until('no spools', () => text('.spools__none') === 'No spools match.');
  $('.spools .check__input').click();
  await until('no sealed spools', () => text('.spools__none') === 'No sealed spools match. Turn off Sealed only to include opened spools.');
  FRESH();
""",
    "search_error": r"""
  await waitPage(); stub(/^find\?/, () => reply({ error: 'boom' }, 500));
  typeIn(search(), 'pla');
  await until('the words of 04 3.6 and Try again', () => text('.spools__find').includes('The Hub hit an error it did not expect.') && button('Try again', $('.spools__find')));
""",
    "search_cut": r"""
  await waitPage();
  stub(/^find\?/, () => reply({ matches: 1, filaments: [{ filament_id: 1, vendor: 'Polymaker', name: 'PolyTerra PLA Charcoal Black', material: 'PLA', net_g: 1000, tare_g: 200,
    color_hex: '2B2B2E', spools: [{ spool_id: 1, location: 'Rack 1', remaining_g: 900, sealed: true, lot: 'L-42', tagged: true }] }], truncated: true, total: 61, offset: 0, has_more: true }));
  typeIn(search(), 'pla');
  await until('the cut line', () => text('.spools__results').includes('More spools match. Type more of the name to narrow it down.'));
  need('the row says place, weight, Sealed, tag and lot', text('.spools__row-text').includes('Rack 1 · 900 g · Sealed · Has a tag · Lot L-42'));
""",
    "sealed_remembered": r"""
  await waitPage();
  if (localStorage.getItem('spoolwarden.sealedOnly') === null) {                // the first pass turns it on; the next passes load the page with it on
    $('.spools .check__input').click();
    await until('stored', () => localStorage.getItem('spoolwarden.sealedOnly') === '1');
    return;
  }
  need('the box loads checked and only the sealed spools are listed', $('.spools .check__input').checked && $$('.spools__row').length === 2);
""",
    "sheet_from_row": r"""
  await waitPage(); const first = $('.spools__row'); first.click();
  const d = await sheetOpen();
  need('the address is the spool', /^#spools\/\d+$/.test(location.hash) && text('dialog[open] .sheet__title') === 'Spool ' + location.hash.split('/')[1]);
  need('the document title names the spool', document.title.startsWith('Spool ' + location.hash.split('/')[1] + ' · '));
  $('dialog[open] [aria-label="Close"]').click();
  await until('back to the list', () => location.hash === '#spools' && !$('dialog[open]'));
""",
    "sheet_history": r"""
  await waitPage();
  stub(/^activity/, () => reply({ events: [
    // the Hub answers the newest events oldest first (D1); the sheet shows them newest first
    { id: 30, at: '2026-11-16T09:30:00Z', kind: 'spool.weighed', text: 'Weighed: 640 g left.', actor: { type: 'cli', name: 'command line' }, undo: { possible: false, why_not: 'changed_since' }, undone: true },
    { id: 31, at: '2026-11-17T20:00:00Z', kind: 'spool.moved', text: 'Moved Polymaker PLA to Shelf B.', actor: { type: 'device', name: 'Sam phone' }, undo: { possible: true }, undone: false }] }));
  $('.spools__row').click();
  const d = await sheetReady();
  await until('the last events', () => $$('dialog[open] .history__row').length === 2);
  need('the text and who did it', text('dialog[open] .history__row').includes('Moved Polymaker PLA to Shelf B.') && text('dialog[open] .history__row').includes('by Sam phone'));
  need('a put back one says so', $$('dialog[open] .history__row')[1].textContent.includes('(put back)'));
""",
    "sheet_history_none": r"""
  await waitPage();
  $('.spools__row').click();
  const d = await sheetReady();
  await new Promise((r) => setTimeout(r, 300));
  need('a Hub with no activity route shows no list and no error', !$('dialog[open] .history__row') && !$('dialog[open] .history__list'));
""",
    "sheet_open": r"""
  const d = await sheetReady();
  need('titled by the spool', text('dialog[open] .sheet__title') === 'Spool __ID__' && document.title.startsWith('Spool __ID__ · '));
  need('the summary names the filament and the place', text('.spools__sum-text').includes('Polymaker PolyTerra PLA Charcoal Black') && /Sealed stock · 1000 g left · Sealed/.test(text('.spools__sum-text')));
  need('the open part with its tag line', text('.spools__part-title') === 'Open it and link the tag' && text('.spools__sheet-tag') === "No tag read yet: tap the spool's tag on a reader.");
  const w = field('Weight with spool', d), l = field('Location', d), hu = field('Box humidity', d);
  need('three optional fields with their units and hints', w && l && hu && w.textContent.includes('(optional)') && w.textContent.includes('g') && hu.textContent.includes('%')
    && l.textContent.includes('Leave empty to choose automatically.') && hu.querySelector('input').placeholder === 'From the box hygrometer');
  const link = button('Link tag and open');
  need('Link says why it waits', reason(link) === 'Preview first: nothing changes until you link.' && !!button('Preview'));
  need('the other actions, Mark empty last and apart', ['Update weight', 'Move', 'Mark empty'].every((x) => button(x)) && !button('Load into a printer') && button('Mark empty').closest('.spools__danger'));
  need('the three open actions are not disabled', ['Update weight', 'Move', 'Mark empty'].every((x) => !button(x).getAttribute('aria-disabled')));
""",
    "sheet_scale": r"""
  await waitPage(); await tap({ scale: { grams: 1212, age_seconds: 8 } });
  location.hash = '#spools/__ID__';
  const d = await sheetReady();
  need('the weight is filled from the scale, and says so', field('Weight with spool', d).querySelector('input').value === '1212' && field('Weight with spool', d).textContent.includes('Filled in from the Weigh Station scale, 8 s ago'));
  need('the tag line names the tap', text('.spools__sheet-tag') === 'Tag: 04:77:90:E1, tapped 12 s ago on the Weigh Station');
  typeIn(field('Weight with spool', d).querySelector('input'), '1100');
  await tap({ read_at: 1700000200, age_seconds: 2, scale: { grams: 1300, age_seconds: 2 } });
  await until('the new tap', () => text('.spools__sheet-tag').includes('tapped 2 s ago'));
  need('a typed weight is not overwritten by a new tap', field('Weight with spool', d).querySelector('input').value === '1100');
""",
    "sheet_preview": r"""
  const d = await sheetReady(); await tap({});
  window.__open = []; stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); window.__open.push(b); return reply({ output: 'tag 04:77:90:E1 will be linked to spool __ID__\ndry run: nothing changed', exit_code: 0 }); });
  typeIn(field('Weight with spool', d).querySelector('input'), '1212');
  button('Preview').click();
  await until('the preview', () => out('Preview ready. Nothing is saved yet.'));
  need('the Hub text sits under it in a code block', $('.spools__sheet .code') && $('.spools__sheet .code').textContent.includes('dry run: nothing changed'));
  need('the request is the one of today', JSON.stringify(window.__open[0]) === JSON.stringify({ spool: __ID__, gross: '1212', location: '', humidity: '', nfc_id: '04:77:90:E1', read_at: 1700000000, dry_run: true }));
  need('Link is available', reason(button('Link tag and open')) === null && button('Link tag and open').getAttribute('aria-disabled') !== 'true');
  typeIn(field('Weight with spool', d).querySelector('input'), '1300');
  need('an edit asks for a new preview', reason(button('Link tag and open')) === 'You changed the weight. Preview again.');
""",
    "sheet_preview_problem": r"""
  const d = await sheetReady();
  stub(/^open$/, () => reply({ output: 'No tag read on any reader yet: tap the tag on a reader first.', exit_code: 1 }));
  button('Preview').click();
  await until('the problem', () => out('The Hub found a problem. Nothing was changed.'));
  need('the Hub text under it', $('.spools__sheet .code').textContent.includes('No tag read on any reader yet'));
  need('Link says to fix and preview again', reason(button('Link tag and open')) === 'The Hub found a problem. Fix it and preview again.');
""",
    "sheet_link": r"""
  const d = await sheetReady(); await tap({});
  window.__open = []; stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); window.__open.push(b); return reply({ output: b.dry_run ? 'dry run: nothing changed' : 'Spool __ID__ opened and tag 04:77:90:E1 linked.', exit_code: 0, nfc_id: '4:77:90:e1', read_at: 1700000000 }); });
  typeIn(field('Weight with spool', d).querySelector('input'), '1212'); typeIn(field('Location', d).querySelector('input'), 'Rack 1'); typeIn(field('Box humidity', d).querySelector('input'), '41,5');
  button('Preview').click();
  await until('the preview', () => out('Preview ready.') && reason(button('Link tag and open')) === null);
  button('Link tag and open').click();
  await until('the link', () => out('Spool __ID__ is open'));
  need('the Hub text follows it', $('.spools__sheet .code').textContent.includes('tag 04:77:90:E1 linked'));
  need('the real request is the one of today', JSON.stringify(window.__open[1]) === JSON.stringify({ spool: __ID__, gross: '1212', location: 'Rack 1', humidity: '41.5', nfc_id: '4:77:90:e1', read_at: 1700000000, dry_run: false }));
  need('a toast says it', text('.toasts').includes('Spool __ID__ opened.'));
  need('the fields are clear and Link waits again', ['Weight with spool', 'Location', 'Box humidity'].every((l) => field(l, $('dialog[open]')).querySelector('input').value === '') && reason(button('Link tag and open')) === 'Preview first: nothing changes until you link.');
""",
    "sheet_link_refused": r"""
  const d = await sheetReady();
  stub(/^open$/, (u, i) => JSON.parse(i.body).dry_run ? reply({ output: 'dry run: nothing changed', exit_code: 0 }) : reply({ error: 'Tag 04:77:90:E1 is already linked to spool 2: say so to move it.' }, 409));
  button('Preview').click();
  await until('the preview', () => reason(button('Link tag and open')) === null);
  button('Link tag and open').click();
  await until('the refusal', () => out('Tag 04:77:90:E1 is already linked to spool 2'));
  need('the Hub text as given, no code block, Link still there', !$('.spools__sheet .code') && !!button('Link tag and open'));
""",
    "sheet_weight": r"""
  const d = await sheetReady(); button('Update weight').click();
  const form = await until('the form', () => $('.spools__form:not([hidden])'));
  need('the form asks for the weight', field('Weight with spool', form).textContent.includes('Put the spool on the scale and type what it shows.') && button('Update weight').getAttribute('aria-expanded') === 'true');
  need('Save weight says why it waits', reason(button('Save weight')) === 'Enter the weight to see the result first.');
  const input = field('Weight with spool', form).querySelector('input'); typeIn(input, '1012');
  button('Preview', form).click();
  await until('the remaining', () => /Remaining changes from \d+ g to 812 g\./.test(text('.result', form)));
  need('Save weight is available', reason(button('Save weight')) === null);
  typeIn(input, '1100');
  need('an edit asks for a new preview', reason(button('Save weight')) === 'You changed the weight. Preview again.');
""",
    "sheet_weight_saved": r"""
  const d = await sheetReady(); button('Update weight').click();
  const form = await until('the form', () => $('.spools__form:not([hidden])'));
  typeIn(field('Weight with spool', form).querySelector('input'), '1012'); button('Preview', form).click();
  await until('the remaining', () => reason(button('Save weight')) === null);
  button('Save weight').click();
  await until('saved', () => out('Weight updated: 812 g left.'));
  await until('the toast', () => text('.toasts').includes('Weight updated: 812 g left.'));        // after the result line: the page first asks the Hub whether Undo can be offered, and under load that answer is late
  need('the summary follows and the form is closed', text('.spools__sum-text').includes('812 g left') && $('.spools__form').hidden && text('.toasts').includes('Weight updated: 812 g left.'));
""",
    "sheet_weight_refused": r"""
  const d = await sheetReady(); button('Update weight').click();
  const form = await until('the form', () => $('.spools__form:not([hidden])'));
  typeIn(field('Weight with spool', form).querySelector('input'), '50'); button('Preview', form).click();
  await until('the Hub says it', () => text('.result', form).includes('below the spool tare'));
  need('the field shows it', !field('Weight with spool', form).querySelector('.field__error').hidden);
  need('Save weight still waits', reason(button('Save weight')) !== null);
  typeIn(field('Weight with spool', form).querySelector('input'), '');
  button('Preview', form).click();
  need('an empty weight is asked for in words', field('Weight with spool', form).querySelector('.field__error').textContent.includes('Enter grams above 0.'));
""",
    "sheet_move": r"""
  const d = await sheetReady(); button('Move').click();
  const menu = await until('the menu', () => $('dialog[open] .menu'));
  const items = $$('.menu__item', menu);
  need('the four places, the current one marked', items.length === 4 && items.filter((i) => i.getAttribute('aria-disabled') === 'true' && i.textContent.includes('Now here')).length === 1);
  const pick = items.find((i) => i.getAttribute('aria-disabled') !== 'true'), to = pick.querySelector('.menu__label').firstChild.textContent;
  pick.click();
  await until('moved', () => out('Moved to ' + to + '.'));
  need('Undo is offered, and says where it goes', $$('.spools__sheet .result .btn').some((b) => b.textContent.trim() === 'Undo') && text('.spools__sum-text').includes(to) && out('Undo returns it to'));
""",
    "sheet_move_storage": r"""
  const d = await sheetReady();
  const at = text('.spools__sum-text .muted').split(' \u00b7 ')[0];
  const STORE = { locations: [
    { id: 'loc-1', name: 'Sealed stock', type: 'bulk', limit: null, count: null, used: 30, free: null, fill: 'none', materials: [], overflow: false, default_overflow: false, sealed: true, position: 1 },
    { id: 'loc-2', name: 'Rack 1', type: 'bulk', limit: 20, count: null, used: 18, free: 2, fill: 'materials', materials: ['PLA'], overflow: false, default_overflow: false, sealed: false, position: 2 },
    { id: 'loc-3', name: 'Rack 2', type: 'bulk', limit: 20, count: null, used: 20, free: 0, fill: 'materials', materials: ['PLA'], overflow: false, default_overflow: false, sealed: false, position: 3 },
    { id: 'loc-4', name: 'Storage box', type: 'containers', prefix: 'Storage box ', containers: Array.from({ length: 12 }, (_, i) => ({ name: 'Storage box ' + String(i + 1).padStart(2, '0'), number: i + 1, taken: true })), limit: null, count: 12, used: 12, free: 0, fill: 'any', materials: [], overflow: false, default_overflow: false, sealed: false, position: 4 },
    { id: 'loc-5', name: 'Dry box', type: 'containers', prefix: 'Dry bin ', containers: [{ name: 'Dry bin 1', number: 1, taken: true }, { name: 'Dry bin 2', number: 2, taken: false }, { name: 'Dry bin 3', number: 3, taken: false }, { name: 'Dry bin 4', number: 4, taken: false }], limit: null, count: 4, used: 1, free: 3, fill: 'none', materials: [], overflow: false, default_overflow: false, sealed: false, position: 5 },
    { id: 'loc-6', name: 'Overflow', type: 'bulk', limit: 5, count: null, used: 9, free: 0, fill: 'none', materials: [], overflow: true, default_overflow: true, sealed: false, position: 6 }],
    order_by_material: [{ material: 'PLA', locations: ['Rack 1', 'Rack 2', 'Overflow'] }], everything_else: ['Storage box', 'Overflow'] };
  const other = LOCATIONS.find((l) => l !== at); STORE.locations[0].name = 'Spare shelf'; STORE.locations[5].name = 'Spare overflow';
  STORE.locations[1].name = at; STORE.locations[1].used = 7; STORE.locations[2].name = other;
  stub(/^storage$/, () => reply(STORE)); await refreshStorage();
  button('Move').click();
  const menu = await until('the menu', () => $('dialog[open] .menu'));
  const items = $$('.menu__item', menu), row = (n) => items.find((i) => i.querySelector('.menu__label').firstChild.textContent === n);
  need('every place of the list, in order', items.map((i) => i.querySelector('.menu__label').firstChild.textContent).join('|') === ['Spare shelf', at, other, 'Storage box', 'Dry box', 'Spare overflow'].join('|'));
  need('the current place says so and the others say how full they are', row(at).getAttribute('aria-disabled') === 'true' && row(at).textContent.includes('Now here')
    && row(other).textContent.includes('Full') && row('Dry box').textContent.includes('3 free') && row('Spare overflow').textContent.includes('Full'));
  need('a full place can be chosen', row(other).getAttribute('aria-disabled') !== 'true');
  row(other).click();
  await until('moved', () => out('Moved to ' + other + '.'));
""",
    "sheet_move_undo": r"""
  const d = await sheetReady(); button('Move').click();
  const menu = await until('the menu', () => $('dialog[open] .menu'));
  const pick = $$('.menu__item', menu).find((i) => i.getAttribute('aria-disabled') !== 'true'), to = pick.querySelector('.menu__label').firstChild.textContent;
  const was = text('.spools__sum-text .muted').split(' · ')[0];
  pick.click();
  await until('moved', () => out('Moved to ' + to + '.'));
  $$('.spools__sheet .result .btn').find((b) => b.textContent.trim() === 'Undo').click();
  await until('moved back', () => out('Moved to ' + was + '.') && !$$('.spools__sheet .result .btn').some((b) => b.textContent.trim() === 'Undo'));
""",
    "sheet_empty_ask": r"""
  const d = await sheetReady(); button('Mark empty').click();
  const ask = await until('the question', () => $('dialog.dialog[open]'));
  need('it asks in words', text('.dialog__title', ask) === 'Mark spool __ID__ empty?' && text('.dialog__text', ask) === 'Prusament PLA Galaxy Silver will be marked as used up.'
    && button('Cancel', ask) && button('Mark empty', ask).classList.contains('btn--danger'));
""",
    "sheet_empty_done": r"""
  const d = await sheetReady();
  if (button('Mark empty').getAttribute('aria-disabled') !== 'true') {              // the first pass marks it; the next passes find it empty
    button('Mark empty').click();
    const ask = await until('the question', () => $('dialog.dialog[open]')); button('Mark empty', ask).click();
    await until('marked', () => out('Marked empty.'));
  }
  await until('the summary', () => text('.spools__sum-text').includes('Empty'));
  need('Update weight and Mark empty say why', reason(button('Update weight')) === 'This spool is marked empty.' && reason(button('Mark empty')) === 'This spool is marked empty.');
  need('Move stays', !button('Move').getAttribute('aria-disabled'));
  need('an empty spool is not opened: Preview and Link say why', reason(button('Preview')) === 'This spool is marked empty.' && reason(button('Link tag and open')) === 'This spool is marked empty.');
""",
    "sheet_race_weight": r"""
  const d = await sheetReady(); await tap({});
  const bodies = [];
  let release; stub(/^open$/, (u, i) => { bodies.push(JSON.parse(i.body)); return new Promise((ok) => { release = () => ok(new Response(JSON.stringify({ output: 'dry run: nothing changed', exit_code: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } })); }); });
  const w = field('Weight with spool', d).querySelector('input');
  typeIn(w, '1212'); button('Preview').click(); await until('the preview is out', () => bodies.length === 1);
  typeIn(w, '999'); release();
  await until('the old answer is dropped', () => reason(button('Link tag and open')) === 'You changed the weight. Preview again.' && !button('Preview').getAttribute('aria-busy'));
  need('no "Preview ready" for a weight that was not previewed', !out('Preview ready.'));
  button('Link tag and open').click(); await sleep(300);
  need('Link sends nothing', bodies.length === 1 && bodies[0].gross === '1212' && bodies[0].dry_run === true);
""",
    "sheet_race_tag": r"""
  const d = await sheetReady(); await tap({});
  const bodies = [];
  let release; stub(/^open$/, (u, i) => { bodies.push(JSON.parse(i.body)); return new Promise((ok) => { release = () => ok(new Response(JSON.stringify({ output: 'dry run: nothing changed', exit_code: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } })); }); });
  button('Preview').click(); await until('the preview is out', () => bodies.length === 1);
  await tap({ nfc_id: '04:AA:BB:CC', read_at: 1700000500 });
  await until('the sheet names the newer tag', () => text('.spools__sheet-tag').includes('04:AA:BB:CC'));
  release();
  await until('the old answer is dropped, for the tag', () => reason(button('Link tag and open')) === 'A new tag was tapped. Preview again.' && !button('Preview').getAttribute('aria-busy'));
  button('Link tag and open').click(); await sleep(300);
  need('Link sends nothing for a tag that was not previewed', bodies.length === 1);
""",
    "sheet_race_link": r"""
  const d = await sheetReady(); await tap({});
  const bodies = []; let release = null;
  stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); bodies.push(b); if (b.dry_run) return reply({ output: 'dry run: nothing changed', exit_code: 0, nfc_id: '4:77:90:e1', read_at: 1700000000 });
    return new Promise((ok) => { release = () => ok(new Response(JSON.stringify({ output: 'opened', exit_code: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } })); }); });
  typeIn(field('Weight with spool', d).querySelector('input'), '1212'); button('Preview').click();
  await until('previewed', () => out('Preview ready.') && reason(button('Link tag and open')) === null);
  button('Link tag and open').click(); await until('the link is out', () => bodies.length === 2 && release);
  button('Preview').click(); await sleep(300);
  need('a Preview pressed while Link is out sends nothing', bodies.length === 2);
  release();
  await until('opened', () => out('Spool __ID__ is open'));
  await sleep(300);
  need('two requests in all, the real one with what was previewed', bodies.length === 2 && JSON.stringify(bodies[1]) === JSON.stringify({ spool: __ID__, gross: '1212', location: '', humidity: '', nfc_id: '4:77:90:e1', read_at: 1700000000, dry_run: false }));
  need('Link waits again', reason(button('Link tag and open')) === 'Preview first: nothing changes until you link.');
""",
    "sheet_race_save": r"""
  const d = await sheetReady(); button('Update weight').click();
  const form = await until('the form', () => $('.spools__form:not([hidden])')), input = field('Weight with spool', form).querySelector('input');
  const bodies = []; let release = null;
  const view = (g) => ({ id: __ID__, location: 'Sealed stock', remaining_g: g - 200, net_g: 1000, tare_g: 200, tag: null, state: 'sealed', vendor: 'Polymaker', name: 'PolyTerra PLA Charcoal Black', material: 'PLA', color_hex: '2B2B2E', lot: null });
  stubPost(/^spools\/\d+$/, (u, i) => { const b = JSON.parse(i.body); bodies.push(b); const r = () => new Response(JSON.stringify({ spool: {}, view: view(Number(b.gross)), before: view(1200), dry: b.dry_run }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    return bodies.length === 1 ? new Promise((ok) => { release = () => ok(r()); }) : Promise.resolve(r()); });
  typeIn(input, '1012'); button('Preview', form).click(); await until('the preview is out', () => bodies.length === 1);
  typeIn(input, '5000'); release();
  await until('the old answer is dropped', () => reason(button('Save weight')) === 'You changed the weight. Preview again.' && !button('Preview', form).getAttribute('aria-busy'));
  need('no "Remaining changes" for a weight that was not previewed', !text('.result', form).includes('Remaining changes'));
  button('Save weight').click(); await sleep(300);
  need('Save sends nothing', bodies.length === 1);
  button('Preview', form).click(); await until('previewed', () => reason(button('Save weight')) === null && text('.result', form).includes('Remaining changes from 1000 g to 4800 g.'));
  button('Save weight').click(); await until('saved', () => bodies.length === 3);
  need('Save sends the previewed weight', bodies[1].gross === '5000' && bodies[1].dry_run === true && bodies[2].gross === '5000' && bodies[2].dry_run === false);
""",
    "sheet_move_twice": r"""
  const d = await sheetReady();
  const log = []; spy(/^spools\/\d+$/, log);
  const where = () => text('.spools__sum-text .muted').split(' · ')[0], orig = where();
  const undo = () => $$('.spools__sheet .result .btn').find((b) => b.textContent.trim() === 'Undo');
  const move = async (not) => {
    button('Move').click();
    const menu = await until('the menu', () => $('dialog[open] .menu'));
    const pick = $$('.menu__item', menu).find((i) => i.getAttribute('aria-disabled') !== 'true' && i.querySelector('.menu__label').firstChild.textContent !== not);
    const to = pick.querySelector('.menu__label').firstChild.textContent; pick.click();
    await until('moved to ' + to, () => out('Moved to ' + to) && where().startsWith(to)); return to;
  };
  const one = await move(orig), two = await move(orig);
  need('two different places, neither the first', one !== two && two !== orig && one !== orig);
  need('Undo is offered after the second move', !!undo());
  undo().click();
  await until('back where it was before the first move', () => where() === orig && out('Moved to ' + orig + '.') && !undo());
  need('the requests are the two moves and the undo', log.length === 3 && log[2].location === orig && log.every((b) => b.dry_run === false));
""",
    "sheet_tap_refused": r"""
  const d = await sheetReady(); await tap({});
  const bodies = [];
  stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); bodies.push(b);
    return b.dry_run ? reply({ output: 'dry run: nothing changed', exit_code: 0, nfc_id: '4:77:90:e1', read_at: 1700000000 }) : reply({ error: 'A new tag was tapped. Preview again.', code: 'tap_changed' }, 409); });
  button('Preview').click(); await until('previewed', () => reason(button('Link tag and open')) === null);
  need('Preview names the tap it looked at', bodies[0].nfc_id === '04:77:90:E1' && bodies[0].read_at === 1700000000);
  button('Link tag and open').click();
  await until('refused', () => text('.spools__sheet-note') === 'A new tag was tapped. Preview again.' && reason(button('Link tag and open')) === 'A new tag was tapped. Preview again.');
  need('Link named the same tap', bodies[1].nfc_id === '4:77:90:e1' && bodies[1].read_at === 1700000000 && bodies[1].dry_run === false);
  await tap({ nfc_id: '04:AA:BB:CC', read_at: 1700000600 });                               // the poll catches up: the reason is not lost
  await until('the sheet names the newer tag', () => text('.spools__sheet-tag').includes('04:AA:BB:CC')); await sleep(200);
  need('the reason stays after the poll', reason(button('Link tag and open')) === 'A new tag was tapped. Preview again.');
  button('Link tag and open').click(); await sleep(300);
  need('Link sends nothing until a new Preview', bodies.length === 2);
""",
    "sheet_unread": r"""
  await waitPage();
  let release; const log = []; const real = window.fetch.bind(window);
  window.fetch = (u, i) => { const p = String(u).split('/api/')[1] || '';
    if ((i || {}).method === 'POST') log.push(p);
    return /^spools\/\d+$/.test(p) && !(i && i.method === 'POST') ? new Promise((ok) => { release = () => ok(real(u, i)); }) : real(u, i); };
  location.hash = '#spools/__ID__';
  await until('the sheet', () => $('dialog[open].sheet') && release);
  need('Preview and Link say the spool is being read', reason(button('Preview')) === 'Loading Spool __ID__…' && reason(button('Link tag and open')) === 'Loading Spool __ID__…');
  button('Preview').click(); button('Link tag and open').click(); await sleep(300);
  need('nothing is sent before the spool is read', log.length === 0);
  release();
  await until('read', () => !$('.spools__sum .skeleton') && reason(button('Link tag and open')) === 'Preview first: nothing changes until you link.' && !button('Preview').getAttribute('aria-disabled'));
""",
    "sheet_move_wait": r"""
  const d = await sheetReady(); let release = null;
  stubPost(/^spools\/\d+$/, (u, i) => { const b = JSON.parse(i.body); return new Promise((ok) => { release = () => ok(fetchReal(u, i)); }); });
  button('Move').click();
  let menu = await until('the menu', () => $('dialog[open] .menu'));
  const first = $$('.menu__item', menu).find((x) => x.getAttribute('aria-disabled') !== 'true'); first.click();
  await until('the move is out', () => release);
  button('Move').click();
  menu = await until('the menu again', () => $('dialog[open] .menu'));
  need('every place says it waits', $$('.menu__item', menu).every((x) => x.getAttribute('aria-disabled') === 'true' && x.textContent.includes('Moving…')));
  release();
""",
    "sheet_undo_failed": r"""
  const d = await sheetReady();
  button('Move').click();
  const menu = await until('the menu', () => $('dialog[open] .menu'));
  const pick = $$('.menu__item', menu).find((i) => i.getAttribute('aria-disabled') !== 'true'), to = pick.querySelector('.menu__label').firstChild.textContent, was = text('.spools__sum-text .muted').split(' · ')[0];
  pick.click();
  await until('moved, with where Undo goes', () => out('Moved to ' + to + '. Undo returns it to ' + was + '.'));
  stubPost(/^spools\/\d+$/, () => reply({ error: 'boom' }, 500));
  $$('.spools__sheet .result .btn').find((b) => b.textContent.trim() === 'Undo').click();
  await until('the failure', () => out('The Hub hit an error') && $$('.spools__sheet .result .btn').some((b) => b.textContent.trim() === 'Try again'));
  await sleep(5600);
  need('the error and Try again stay after the Undo window', !!out('The Hub hit an error') && !out('Moved to ' + was + '.') && $$('.spools__sheet .result .btn').some((b) => b.textContent.trim() === 'Try again'));
""",
    "sheet_link_unseen": r"""
  const d = await sheetReady();
  need('the page shows no tag', text('.spools__sheet-tag') === "No tag read yet: tap the spool's tag on a reader.");
  const bodies = [];
  stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); bodies.push(b); return reply({ output: b.dry_run ? 'dry run: nothing changed' : 'opened', exit_code: 0, nfc_id: '4:aa:bb:cc', read_at: 55 }); });
  button('Preview').click(); await until('previewed', () => reason(button('Link tag and open')) === null && out('Preview ready.'));
  need('Preview names no tap: the page had none to name', !('nfc_id' in bodies[0]) && !('read_at' in bodies[0]));
  button('Link tag and open').click(); await until('opened', () => out('Spool __ID__ is open'));
  need('Link names the tap the Hub used for the preview', bodies[1].nfc_id === '4:aa:bb:cc' && bodies[1].read_at === 55 && bodies[1].dry_run === false);
""",
    "sheet_poll_between": r"""
  const d = await sheetReady();
  need('the page shows no tag', text('.spools__sheet-tag') === "No tag read yet: tap the spool's tag on a reader.");
  const bodies = [], polls = [];
  stub(/^open$/, (u, i) => { const b = JSON.parse(i.body); bodies.push(b); return reply({ output: b.dry_run ? 'dry run: nothing changed' : 'opened', exit_code: 0, nfc_id: '4:aa:bb:cc', read_at: 55 }); });
  button('Preview').click(); await until('previewed', () => reason(button('Link tag and open')) === null && out('Preview ready.'));
  // a poll that brings no tap: still no tag, but not the answer the page last had
  stub(/^tag$/, () => { polls.push('none'); return reply({ nfc_id: null, read_at: 7, age_seconds: null, reader: null, scale: null, text: '' }); });
  await until('the poll without a tap is answered', () => { repoll(); return polls.length > 0; });
  // then the poll that brings the tap the Preview already named
  stub(/^tag$/, () => { polls.push('tap'); return reply(TAG({ nfc_id: '04:AA:BB:CC', read_at: 55 })); });
  await until('the sheet names the tap', () => { repoll(); return text('.spools__sheet-tag').includes('04:AA:BB:CC'); });
  need('neither poll made the Preview out of date: ' + reason(button('Link tag and open')), reason(button('Link tag and open')) === null && button('Link tag and open').getAttribute('aria-disabled') !== 'true');
  button('Link tag and open').click(); await until('opened', () => out('Spool __ID__ is open'));
  need('Link names the previewed tap', bodies.length === 2 && bodies[1].nfc_id === '4:aa:bb:cc' && bodies[1].read_at === 55 && bodies[1].dry_run === false);
""",
    "sheet_tap_again_unseen": r"""
  const d = await sheetReady();
  need('the page shows no tag', text('.spools__sheet-tag') === "No tag read yet: tap the spool's tag on a reader.");
  stub(/^open$/, () => reply({ output: 'dry run: nothing changed', exit_code: 0, nfc_id: '4:aa:bb:cc', read_at: 55 }));      // the Hub writes the id as bytes in lower case
  button('Preview').click(); await until('previewed', () => reason(button('Link tag and open')) === null && out('Preview ready.'));
  await tap({ nfc_id: '04:AA:BB:CC', read_at: 55 });                                      // the raw form of the previewed tap
  need('the previewed tap is not new', reason(button('Link tag and open')) === null);
  await tap({ nfc_id: '04:AA:BB:CC', read_at: 56, age_seconds: 2 });                      // the same tag, tapped again
  await until('the tap is shown', () => text('.spools__sheet-tag').includes('tapped 2 s ago'));
  need('the reason says it was tapped again, not that a new tag came', reason(button('Link tag and open')) === 'The tag was tapped again. Preview again.');
""",
    "sheet_tap_again": r"""
  const d = await sheetReady(); await tap({});
  stub(/^open$/, () => reply({ output: 'dry run: nothing changed', exit_code: 0, nfc_id: '4:77:90:e1', read_at: 1700000000 }));
  button('Preview').click(); await until('previewed', () => reason(button('Link tag and open')) === null && out('Preview ready.'));
  await tap({ read_at: 1700000900, age_seconds: 2 });                                      // the same tag, tapped again
  await until('the tap is shown', () => text('.spools__sheet-tag').includes('tapped 2 s ago'));
  need('the reason says it was tapped again', reason(button('Link tag and open')) === 'The tag was tapped again. Preview again.');
""",
    "sheet_read_failed": r"""
  await waitPage(); let n = 0; const real = window.fetch.bind(window);
  window.fetch = (u, i) => { const p = String(u).split('/api/')[1] || ''; return /^spools\/\d+$/.test(p) && !(i && i.method === 'POST') && n++ === 0 ? reply({ error: 'boom' }, 500) : real(u, i); };
  location.hash = '#spools/__ID__';
  const d = await sheetOpen();
  await until('the error with Try again', () => button('Try again', d) && text('.spools__sum', d).includes('The Hub hit an error'));
  need('Preview and Link say the spool could not be read', reason(button('Preview')) === 'This spool could not be read yet. Use Try again at the top.' && reason(button('Link tag and open')) === 'This spool could not be read yet. Use Try again at the top.');
  button('Try again', d).click();
  await until('read', () => !$('.spools__sum .skeleton') && text('.spools__sum-text') && reason(button('Link tag and open')) === 'Preview first: nothing changes until you link.' && !button('Preview').getAttribute('aria-disabled'));
""",
    "sheet_missing": r"""
  await until('the line', () => $('dialog[open] .result[data-state=bad]') && text('dialog[open]').includes('was not found'));
  const seen = (l) => { const b = button(l); return !!b && b.getClientRects().length > 0; };
  need('the Hub text, and nothing to act on', text('dialog[open]').includes('spool 99999 was not found') && !seen('Preview') && !seen('Mark empty'));
""",
}
SP_AT = {"sheet_history": "#spools", "sheet_history_none": "#spools", "sheet_from_row": "#spools", "sheet_unread": "#spools", "sheet_read_failed": "#spools", "sheet_missing": "#spools/99999", "sheet_empty_ask": 3, "sheet_empty_done": 2}   # the view, or which spool's sheet it opens
SP_PAGED = {
    "paging": r"""
  await waitPage();
  need('50 rows on the first page and the pager', $$('.spools__row').length === 50 && text('.coll__pager').includes('1–50 of __TOTAL__'));
  button('Next', $('.coll__pager')).click();
  await until('the rest', () => $$('.spools__row').length === __TOTAL__ - 50);
  need('the pager says where it is and the focus is on the first row', text('.coll__pager').includes('51–__TOTAL__ of __TOTAL__') && document.activeElement === $('.spools__row') && button('Previous', $('.coll__pager')));
""",
}
SP_PRINTERS = {
    "tag_linked": r"""
  await waitPage();
  stub(/^printers\/tagged$/, () => reply({ nfc_id: '04:77:90:E1', spool: { id: __ID__, vendor: 'Polymaker', name: 'PolyTerra PLA Charcoal Black', location: 'Rack 1', remaining_g: 900 } }));
  await tap({});
  await until('the link', () => text('.spools__linked').includes('Linked to spool __ID__, Polymaker PolyTerra PLA Charcoal Black'));
  button('Show spool __ID__').click();
  await sheetReady();
  need('the sheet is the spool', text('dialog[open] .sheet__title') === 'Spool __ID__' && location.hash === '#spools/__ID__');
""",
    "load_printers": r"""
  const d = await sheetReady();
  stub(/^printers$/, () => reply({ printers: [{ id: '01P0', name: 'Workshop X1', family: 'bambu', state: 'connected' }, { id: 'sv08', name: 'Corner SV08', family: 'klipper', state: 'offline' }] }));
  need('Load into a printer is offered with the Printers Feature on', !!button('Load into a printer'));
  button('Load into a printer').click();
  await until('the printers', () => text('.spools__step') === 'Load into which printer?' && $$('.spools__load .spools__row').length === 2);
  need('one row per printer, with its state in a word', /Workshop X1.*Connected/.test(text('.spools__load')) && /Corner SV08.*Offline/.test(text('.spools__load')));
""",
    "load_none": r"""
  const d = await sheetReady(); stub(/^printers$/, () => reply({ printers: [] }));
  button('Load into a printer').click();
  await until('the line', () => text('.spools__load').includes('No printers are set up yet. Add one under Printers.'));
""",
    "load_plan": r"""
  const d = await sheetReady();
  stub(/^printers$/, () => reply({ printers: [{ id: '01P0', name: 'Workshop X1', family: 'bambu', state: 'connected' }] }));
  stub(/^printers\/01P0\/state$/, () => reply({ printer: { id: '01P0' }, status: { ams: [{ label: 'AMS 1', type_name: 'AMS 2 Pro', slots: [
    { label: 'A1', color_hex: '2B2B2E', type: 'PLA', spool: { name: 'PolyTerra PLA Charcoal Black', remaining_weight: 900 } }, { label: 'A2', color_hex: '', type: '', spool: null, present: false }] }] } }));
  window.__load = [];
  stub(/^printers\/01P0\/slots\/A2\/load$/, (u, i) => { const b = JSON.parse(i.body); window.__load.push(b); return reply(b.dry_run ? { preset: { name: 'Polymaker PLA' }, nozzle_mm: 0.4, moved_back: [], problems: [] } : { confirmed: true, moved_back: [], problems: [] }); });
  button('Load into a printer').click();
  await until('the printers', () => $$('.spools__load .spools__row').length === 1);
  $('.spools__load .spools__row').click();
  await until('the slots', () => text('.spools__step') === 'Which slot on Workshop X1?' && $$('.spools__load .spools__row').length === 2);
  need('one row per slot, with its spool', text('.spools__load').includes('PolyTerra PLA Charcoal Black · 900 g') && text('.spools__load').includes('Empty'));
  $$('.spools__load .spools__row')[1].click();
  await until('the plan', () => text('.spools__load').includes('Preset: Polymaker PLA') && reason(button('Load')) === null);
  need('the plan is asked as a dry run', JSON.stringify(window.__load[0]) === JSON.stringify({ spool_id: __ID__, dry_run: true }));
""",
    "load_done": r"""
  const d = await sheetReady();
  stub(/^printers$/, () => reply({ printers: [{ id: '01P0', name: 'Workshop X1', family: 'bambu', state: 'connected' }] }));
  stub(/^printers\/01P0\/state$/, () => reply({ printer: { id: '01P0' }, status: { ams: [{ label: 'AMS 1', slots: [{ label: 'A2', color_hex: '', type: '', spool: null }] }] } }));
  window.__load = [];
  stub(/^printers\/01P0\/slots\/A2\/load$/, (u, i) => { const b = JSON.parse(i.body); window.__load.push(b); return reply(b.dry_run ? { preset: { name: 'Polymaker PLA' }, nozzle_mm: 0.4, moved_back: [], problems: [] } : { confirmed: true, moved_back: [], problems: [] }); });
  button('Load into a printer').click();
  await until('the printers', () => $$('.spools__load .spools__row').length === 1); $('.spools__load .spools__row').click();
  await until('the slots', () => $$('.spools__load .spools__row').length === 1); $('.spools__load .spools__row').click();
  await until('the plan', () => reason(button('Load')) === null && !button('Load').getAttribute('aria-busy'));
  button('Load').click();
  await until('loaded', () => out('Loaded into A2.') && $('.spools__load').hidden);
  need('the real load is sent after the plan, and a toast says it', JSON.stringify(window.__load[1]) === JSON.stringify({ spool_id: __ID__, dry_run: false }) && text('.toasts').includes('Loaded into A2.'));
""",
}


def _spools_run(url, name, script, view, *extra, allow=ALLOW):
    ready = "(async () => {" + SP_PRELUDE + script + "})()"
    run = _run("--url", url, "--views", view, "--allow", str(allow), "--ready", ready, *extra)
    assert run.returncode in (0, 1), run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert not out.get("report"), name + ": " + json.dumps(out["report"], indent=1)
    return out


def _at(hub, name, listed):
    """The view of a state and the script with the spool it is about (`__ID__`): the sheet states open the first spool's sheet unless SP_AT says."""
    at = SP_AT.get(name, 0 if name.startswith("sheet_") or name.startswith("load_") else "#spools")
    view = at if isinstance(at, str) else f"#spools/{hub.ids[at]}"
    spool = hub.ids[at] if isinstance(at, int) else hub.ids[0]
    return view, listed[name].replace("__ID__", str(spool))


@pytest.mark.parametrize("name", list(SP_READY))
def test_spools_state_passes_the_audit(spools_hub, name):
    view, script = _at(spools_hub, name, SP_READY)
    assert _spools_run(spools_hub.url, name, script, view)["views"] == 4


@pytest.mark.parametrize("name", list(SP_PRINTERS))
def test_spools_state_with_the_printers_feature_passes_the_audit(spools_hub_printers, name, tmp_path):
    """The Printers Feature is on here, so the Printers screen's own hidden markup is on the page: its findings are listed beside
    the allow-list for this run only (S3.11 rebuilds that screen)."""
    allow = tmp_path / "allow.txt"
    allow.write_text("".join(f.read_text(encoding="utf-8") for f in sorted(ALLOW.glob("*.txt"))) + "field without a label | main#main > section.page > section.hidden > select | 4 | Printers picker (hidden); rebuilt by S3.11\n",
                     encoding="utf-8")
    view, script = _at(spools_hub_printers, name, SP_PRINTERS)
    assert _spools_run(spools_hub_printers.url, name, script, view, allow=allow)["views"] == 4


def test_spools_pages_of_fifty_pass_the_audit(spools_hub_paged):
    script = SP_PAGED["paging"].replace("__TOTAL__", str(SP_BULK + 4))
    assert _spools_run(spools_hub_paged.url, "paging", script, "#spools")["views"] == 4


def test_the_tag_poll_runs_only_while_the_screen_is_shown_and_the_page_is_visible(spools_hub):
    """The design, web app: GET tag every 3 s; it stops when the page is hidden or the screen is left, and starts again at once."""
    script = r"""
  const calls = []; stub(/^tag$/, () => { calls.push(Date.now()); return reply(TAG({})); });
  await until('a first poll', () => calls.length >= 1);
  await sleep(3500); need('it polls again every 3 s while shown', calls.length >= 2);
  const hide = (v) => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => v }); document.dispatchEvent(new Event('visibilitychange')); };
  hide(true); const n = calls.length; await sleep(3600);
  need('no poll while the page is hidden', calls.length === n);
  hide(false); await until('a poll at once when shown again', () => calls.length > n, 1500);
  const m = calls.length; location.hash = '#add'; await sleep(300); const k = calls.length; await sleep(3600);
  need('no poll after the screen is left', calls.length === k);
  location.hash = '#spools'; await until('and at once on coming back', () => calls.length > k, 1500);
  need('the first polls are about 3 s apart', calls[1] - calls[0] >= 2500);
"""
    out = _spools_run(spools_hub.url, "poll", script, "#spools", "--widths", "1280", "--schemes", "light")
    assert out["views"] == 1
# ---- S3.15: the Add to Home Screen sheet and "Cannot reach the Hub" in a headless browser (tests/page_drive.mjs) ----

DRIVER = ROOT / "tests" / "page_drive.mjs"
SHOTS = os.environ.get("FK_SHOTS_DIR")        # set: also save a screenshot of each state (fake data only)
LOOKS = [(375, "light"), (375, "dark"), (1280, "light"), (1280, "dark")]
HOME_PRELUDE = r"""
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const $ = (s, root = document) => root.querySelector(s);
const text = (el) => (el ? el.textContent.trim().replace(/\s+/g, " ") : null);
async function until(look, what, ms = 8000) {
  for (let t = 0; t < ms; t += 50) { const v = look(); if (v) return v; await sleep(50); }
  throw new Error("waited for " + what + "; the page shows: " + text($("main")).slice(0, 300) + " | dialogs: " + [...document.querySelectorAll("dialog")].map((d) => d.open + ":" + text(d).slice(0, 60)) + " | buttons: " + [...document.querySelectorAll("button, a")].filter((b) => /Home/.test(text(b))).map((b) => b.className + ":" + text(b)));
}
const press = (label) => [...document.querySelectorAll("button, a")].find((b) => text(b).startsWith(label));
"""
INSTALL = """
if (innerWidth <= 600) { $(".nav__more").click(); await until(() => $(".more"), "the More sheet"); press("Add to Home Screen").click(); }
else {
  // a desktop Chrome that finds the app installable offers its own prompt: the row then reads "Install app" (04 10.1)
  location.hash = "#settings"; await until(() => press("Add to Home Screen") || press("Install app"), "the Settings page");
  await sleep(1500);
  if (press("Install app")) return { prompt: true, label: text(press("Install app")), sheet: !!$("dialog[open]") };
  press("Add to Home Screen").click();
}
const dlg = await until(() => $("dialog[open] ol.install"), "the install sheet");
return { title: text($("dialog[open] .sheet__title")), steps: [...dlg.querySelectorAll("li")].map(text),
         note: text($("dialog[open] .banner")), done: !!press("Done") };
"""
# The outage is switched on in every new document (from the first line), so the page's own requests sent while it loads are
# held to it too: a Hub that stopped answering also drops the answers still on their way, and one of them arriving now would be
# "the Hub answered" and take the banner away again.
OUTAGE = """
window.__hub = { down: false };
{
  const real = window.fetch, gone = () => Promise.reject(new TypeError("Failed to fetch"));
  window.fetch = (u, o) => (String(u).includes("/api/") ? (__hub.down ? gone() : real(u, o).then((r) => (__hub.down ? gone() : r))) : real(u, o));
}
"""
OFFLINE = """
const hub = window.__hub;
const chip = () => $(".topbar__offline"), banner = () => $(".offline-banner");
const seen = { before: !!banner() && !chip().hidden };
const search = () => api("vendors").catch(() => {});   // any request of the page: the app's own helper
async function lose() { hub.down = true; search(); await until(() => banner(), "the offline banner"); }
// the Hub stops answering: the shell stays, the chip and the banner show
await lose();
seen.chip = text(chip()); seen.chipShown = !chip().hidden; seen.banner = text(banner()); seen.role = banner().getAttribute("role");
seen.icon = !!banner().querySelector("use[href='#i-wifi-off']"); seen.title = text($("h1")); seen.nav = !!$(".nav");
if (__LEAVE__) return seen;
// the Hub answers again, Try now: the banner and the chip go and a toast says so
hub.down = false; press("Try now").focus(); press("Try now").click();
await until(() => !banner(), "the banner to go");
seen.focus = document.activeElement === $("h1"); seen.chipGone = chip().hidden; seen.toast = text($(".toast"));
// the Hub stops again and answers again without a press: the page tries again by itself within 10 s
if (__AUTO__) { await lose(); hub.down = false; await until(() => !banner(), "the automatic retry", 14000); seen.auto = true; }
return seen;
"""


def _drive(url: str, tmp_path, script: str, width: int, scheme: str, shot: str | None = None, init_js: str = "", block_install: bool = True, timeout: int = 300) -> dict:
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    file = tmp_path / "drive.js"
    file.write_text(HOME_PRELUDE + script, encoding="utf-8")
    init = tmp_path / "init.js"       # the browser's own install offer is not taken, so the sheet is what the row opens
    init.write_text(("addEventListener('beforeinstallprompt', (e) => e.stopImmediatePropagation(), true);" if block_install else "") + init_js, encoding="utf-8")
    cmd = [node, str(DRIVER), "--url", url + "#add", "--script", str(file), "--width", str(width), "--scheme", scheme, "--init", str(init)]
    if SHOTS and shot:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        cmd += ["--shot", str(Path(SHOTS) / f"S3-15-{shot}-{width}-{scheme}.png")]
    try:
        run = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired as hung:       # say what the driver had printed (the page script has its own 120 s limit, so this is the driver or the browser)
        part = lambda b: (b.decode("utf-8", "replace") if isinstance(b, bytes) else b) or ""
        pytest.fail(f"the page driver did not end in {timeout} s; it had printed: stdout {part(hung.stdout)[-600:]!r} stderr {part(hung.stderr)[-600:]!r}")
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("the page driver needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing("page driver: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout)


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
@pytest.mark.parametrize("width,scheme", LOOKS)
def test_the_install_sheet_shows_the_three_iphone_steps(served_web, tmp_path, width, scheme):
    out = _drive(served_web.url, tmp_path, INSTALL, width, scheme, "install")
    if out.get("prompt"):                                  # the browser's own install prompt, not the sheet
        assert out["label"].startswith("Install app") and not out["sheet"]
        return
    assert out["title"].startswith("Add ") and out["title"].endswith(" to the Home Screen")
    assert out["steps"] == ["Tap Share in Safari's toolbar (the square with an arrow).", "Choose Add to Home Screen.", "Tap Add."]
    assert out["note"] == "Print alerts on iPhone work only from the Home Screen." and out["done"]


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
@pytest.mark.parametrize("width,scheme", LOOKS)
def test_the_hub_not_answering_shows_the_chip_and_the_banner_and_the_app_recovers(served_web, tmp_path, width, scheme):
    auto = (width, scheme) == (1280, "light")      # the 10 s wait is done once
    out = _drive(served_web.url, tmp_path, OFFLINE.replace("__LEAVE__", "true" if SHOTS else "false").replace("__AUTO__", "false" if SHOTS else str(auto).lower()),
                 width, scheme, "offline", OUTAGE)
    assert out["before"] is False
    assert out["chip"] == "Offline" and out["chipShown"] and out["icon"] and out["role"] == "status" and out["nav"]
    assert out["banner"] == "Needs a look: Cannot reach the Hub. Retrying every 10 s.Try now"
    assert out["title"] == "Add spools"                    # the shell and the page stay
    if not SHOTS:
        assert out["chipGone"] and out["toast"] == "Connected to the Hub again."
        assert out["focus"]                                  # the banner's Try now is gone: focus goes to the heading
        assert out.get("auto", not auto)


MIGRATE = r"""
const log = [], base = BASE, scope = (p) => location.origin + p;
const fakeSub = (ep) => ({ endpoint: ep, unsubscribe: async () => log.push("unsub " + ep), toJSON: () => ({ endpoint: ep }) });
const mk = (p, sub) => ({ scope: scope(p), active: {}, unregister: async () => log.push("unregister " + p),
  pushManager: { getSubscription: async () => sub, subscribe: async (o) => { log.push("subscribe " + o.applicationServerKey.length); return fakeSub("new"); } } });
const real = window.fetch;
window.fetch = async (u, o) => {
  if (!String(u).includes("/api/printers/push/")) return real(u, o);
  log.push(String(u).split("/api/")[1] + " " + ((o && o.body) || ""));
  return new Response(JSON.stringify({ key: "AQID", ok: true }), { headers: { "Content-Type": "application/json" } });
};
Object.defineProperty(Notification, "permission", { get: () => "granted" });
const set = (regs) => { navigator.serviceWorker.getRegistrations = async () => regs; };
const cur = mk(base, null);
set([mk(base + "/", fakeSub("old")), cur]); await migrateAlerts(); const subscribed = log.splice(0);
set([mk(base + "/", null), cur]); await migrateAlerts(); const quiet = log.splice(0);
set([cur]); await migrateAlerts(); const none = log.splice(0);
set([mk(base + "/", fakeSub("old")), cur]); const own = (await ownReg()) === cur;
return { subscribed, quiet, none, own, base };
"""


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_phone_from_0_5_moves_its_alerts_to_the_registration_of_the_app_path(served_web, tmp_path):
    out = _drive(served_web.url, tmp_path, MIGRATE, 1280, "light")
    base = out["base"]
    assert out["own"]                                           # the lookup for alerts picks the registration whose scope is the path
    assert out["subscribed"] == ["printers/push/key ", "subscribe 3", 'printers/push/subscribe {"subscription":{"endpoint":"new"}}',
                                 'printers/push/unsubscribe {"subscription":{"endpoint":"old"}}', "unsub old", f"unregister {base}/"]
    assert out["quiet"] == [f"unregister {base}/"] and out["none"] == []     # no alerts on: only the stale one goes


# the page script: the first subscription the browser makes is refused
TAKEN = r"""
const log = [], base = BASE;
let held = null, made = 0;
const fakeSub = (ep) => ({ endpoint: ep, unsubscribe: async () => { log.push("unsub " + ep); held = null; }, toJSON: () => ({ endpoint: ep }) });
const reg = { scope: location.origin + base, active: {}, pushManager: { getSubscription: async () => held, subscribe: async () => (held = fakeSub("s" + ++made)) } };
const real = window.fetch;
window.fetch = async (u, o) => {
  if (!String(u).includes("/api/printers/push/")) return real(u, o);
  const path = String(u).split("/push/")[1], body = (o && o.body) || "";
  if (path !== "preferences") log.push((path + " " + body).trim());
  const no = path === "subscribe" && body.includes('"s1"');
  return new Response(JSON.stringify(no ? { error: "Subscription is unavailable." } : { key: "AQID", ok: true, schedule: {}, conditions: [] }),
    { status: no ? 400 : 200, headers: { "Content-Type": "application/json" } });
};
Notification.requestPermission = async () => "granted";
Object.defineProperty(Notification, "permission", { get: () => "granted" });
navigator.serviceWorker.register = async () => reg;
navigator.serviceWorker.getRegistrations = async () => [reg];
Object.defineProperty(navigator.serviceWorker, "ready", { get: () => Promise.resolve(reg) });
const panel = (await import(base + "/printers.js")).alertsPanel();
document.body.append(panel);
panel.querySelector("input[type=checkbox], [role=switch]").click();
for (let i = 0; i < 100 && log.filter((x) => x.startsWith("subscribe")).length < 2; i++) await new Promise((r) => setTimeout(r, 50));
await new Promise((r) => setTimeout(r, 300));
return { log };
"""


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_refused_subscription_is_dropped_and_made_once_more(served_web, tmp_path):
    out = _drive(served_web.url, tmp_path, TAKEN, 1280, "light")
    assert [x.split(' {')[0] for x in out["log"]] == ["key", "subscribe", "unsub s1", "subscribe"]
    assert '"s2"' in out["log"][-1]


@pytest.mark.parametrize("width", [375, 768])
def test_the_guided_add_lists_what_was_found_says_a_failed_test_and_adds_anyway(served_guided, width):
    """EV6b: the found list first (the Klipper search), Use this fills the address, a test that fails says so in words and
    holds the add back, Add anyway adds, then the sheet asks whether to map and Later opens the new printer."""
    out = _flow(served_guided, "add-guided", width)
    assert out["foundRow"] and "Shelf Voron" in out["foundText"] and "192.0.2.90:7125" in out["foundText"], json.dumps(out)
    assert out["addressFilled"] == "192.0.2.90", json.dumps(out)
    assert out["failed"] and "could not reach a Klipper printer at 192.0.2.90:7125" in out["failText"], json.dumps(out)
    assert out["cardsDuringFail"] == out["cardsBefore"], json.dumps(out)                   # nothing saved by the failed test
    assert out["mapAsked"] and out["cardsAfter"] == out["cardsBefore"] + 1 and out["hash"].startswith("#printers/"), json.dumps(out)


def test_clear_slot_is_on_every_slot_asks_what_goes_back_and_says_what_was_done(served_guided):
    out = _flow(served_guided, "clear-slot", 375)
    assert out["clearButtons"] == 4 and out["unloadButtons"] == 3, json.dumps(out)           # the empty slot has no Unload, and still Clear slot
    assert "Clear slot A1?" in out["sheet"] and "forgets the spool" in out["sheet"] and "goes back to Rack 1" in out["sheet"], json.dumps(out)
    still = "The printer still shows the old filament for this slot until a spool is loaded."
    assert still in out["sheet"] and still in out["line"], json.dumps(out)                        # in the confirmation AND the result
    assert "Slot A1 cleared." in out["line"] and "not waiting any more" in out["line"], json.dumps(out)


# ----- C1: Recently added's "To check" filter and confidence lines, the install label that follows the browser's offer, and the
# warning badge on Printers (the design, web app 2.1, 7.1 and 10.1; components 7.2) -----
CONF_NAMES = {"check": "Polymaker PolyTerra PLA Charcoal Black", "high": "Bambu Lab PETG HF Orange",
              "hand": "Prusament PLA Galaxy Silver", "low": "Prusament PETG Blue", "cloud": "Overture PLA Matte White"}


def _confidence_history(with_check: bool):
    """Records that carry read confidence: one with a Medium field and one that is not on the label (and, with `with_check`, one
    with two Low fields, and one read by the Cloud reader, which rates nothing, with a Medium field), one read with every field
    High, and one typed by hand (no reading)."""
    def seed(sm):
        engine = {"reader": "local", "model": "example-model", "tier": "standard"}
        everything = ("vendor", "name", "material", "color_hex", "net")

        def add(read_id, item, levels, source="phone", rated=True):
            if levels is not None:
                intake_history.stash_read(read_id, [JPEG], {"items": [{**item, "confidence_levels": levels}], "engine": engine,
                                                           "confidence_rated": rated}, "", None)
            made = inventory.add_and_link(sm, [dict(item)], RULES, False, None)
            return intake_history.record_save(made.saved, source=source, read_id=read_id if levels is not None else None)
        one = {**ITEM, "count": 1}
        if with_check:
            add("c-low", {**one, "vendor": "Prusament", "name": "PETG Blue", "material": "PETG", "color_hex": "2E6FF2"},
                {**{k: "high" for k in everything}, "material": "low", "net": "low"})
            add("c-cloud", {**one, "vendor": "Overture", "name": "PLA Matte White", "color_hex": "F2F2F2"},
                {**{k: "high" for k in everything}, "color_hex": "medium"}, rated=False)
        add("c-medium", one, {**{k: "high" for k in everything}, "color_hex": "medium", "price_per_kg": "not_on_label"} if with_check
            else {k: "high" for k in everything})
        high = {**one, "vendor": "Bambu Lab", "name": "PETG HF Orange", "material": "PETG", "color_hex": "F2762E"}
        add("c-high", high, {k: "high" for k in everything})
        hand = {**one, "vendor": "Prusament", "name": "PLA Galaxy Silver", "color_hex": "8D9199"}
        return add(None, hand, None, source="station")
    return seed


def _served_confidence(with_check, tmp_path, monkeypatch, spoolman_url):
    yield from _serving("waiting", tmp_path, monkeypatch, spoolman_url, _confidence_history(with_check))


@pytest.fixture(params=("with-check", "without-check"))
def served_confidence(request, tmp_path, monkeypatch, spoolman_url):
    """The web app with records that carry read confidence: some to check, or none to check: .url, .views, .hid."""
    yield from _served_confidence(request.param == "with-check", tmp_path, monkeypatch, spoolman_url)


@pytest.mark.parametrize("width", [375, 820])
def test_recent_with_confidence_passes_the_audit_at_phone_and_tablet_width(served_confidence, width):
    run = _run("--url", served_confidence.url, "--views", "#recent", "--widths", str(width))
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["views"] == 1 * 1 * 2 and out["failing"] == 0      # one view, one width, light and dark


# The list as the page draws it: the filter's words, each record's confidence line, and what the filter shows. __WAIT__: the lines
# are made 30 ms after their rows (components.js), so a run that expects lines waits for the first one before it reads any.
RECENT_FILTER = """
location.hash = "#recent";
await until(() => $(".coll--recent .coll__item"), "the list");
__WAIT__
const items = () => [...document.querySelectorAll(".coll--recent .coll__item")];
const title = (i) => text($(".coll__title", i));
const shown = () => items().filter((i) => !i.hidden).map(title);
const out = { options: [...document.querySelectorAll(".coll__toolbar .segmented__option")].map(text), lines: {}, all: shown() };
for (const i of items()) out.lines[title(i)] = text($(".recent__confidence", i));
const choose = (word) => [...document.querySelectorAll(".coll__toolbar .segmented__option")].find((l) => text(l).startsWith(word));
if (choose("To check")) {
  choose("To check").click();
  out.check = shown(); out.checkedRadio = $(".coll__toolbar .segmented__input:checked").value;
  const gone = items().find((i) => i.hidden);
  if (gone) {                                    // the address names a record the filter hides: the list shows all again
    const id = gone.dataset.id;
    location.hash = "#recent/" + id;
    await until(() => { const n = $(`.coll__item[data-id="${id}"]`); return n && !n.hidden; }, "the record the address names to show");
    out.afterAddress = shown(); out.radioAfterAddress = $(".coll__toolbar .segmented__input:checked").value;
  }
  choose("All").click();
  out.back = shown();
}
return out;
"""
WAIT_LINES = 'await until(() => $(".recent__confidence"), "a confidence line");'
# a Hub that does not report read confidence: its list carries no `confidence` (the web app then shows no filter and no line)
NO_CONFIDENCE = """
{
  const real = window.fetch;
  window.fetch = (u, o) => (/\\/api\\/history(\\?|$)/.test(String(u)) ? real(u, o).then(async (r) => {
    const d = await r.json(); for (const x of d.records || []) { delete x.confidence; delete x.confidence_rated; }
    return new Response(JSON.stringify(d), { status: r.status, headers: { "content-type": "application/json" } });
  }) : real(u, o));
}
"""


@pytest.mark.parametrize("width", [375, 820])
def test_the_to_check_filter_and_the_confidence_lines_of_recent(served_confidence, tmp_path, width):
    out = _drive(served_confidence.url, tmp_path, RECENT_FILTER.replace("__WAIT__", WAIT_LINES), width, "light", "recent-confidence")
    names = CONF_NAMES
    if "To check 0" not in out["options"]:                       # with records to check
        assert out["options"] == ["All 5", "To check 3"], json.dumps(out)
        assert out["lines"] == {names["check"]: "Medium: Colour · Not on the label: Price per kg", names["high"]: "High",
                                names["low"]: "Low: check Material, Net weight", names["hand"]: None,
                                names["cloud"]: "Not rated · Medium: Colour"}, json.dumps(out)
        assert sorted(out["check"]) == sorted([names["check"], names["low"], names["cloud"]]) and out["checkedRadio"] == "check", json.dumps(out)
        assert out["afterAddress"] == out["all"] and out["radioAfterAddress"] == "all", json.dumps(out)
    else:                                                    # none to check: the filter is there, and shows nothing
        assert out["options"] == ["All 3", "To check 0"], json.dumps(out)
        assert out["lines"] == {names["check"]: "High", names["high"]: "High", names["hand"]: None}, json.dumps(out)
        assert out["check"] == [] and out["checkedRadio"] == "check", json.dumps(out)
    assert len(out["all"]) == len(out["lines"]) and out["back"] == out["all"], json.dumps(out)


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_hub_that_reports_no_confidence_gets_no_filter_and_no_line(served_web, tmp_path):
    script = RECENT_FILTER.replace("__WAIT__", "await sleep(500);")
    out = _drive(served_web.url, tmp_path, script, 375, "light", None, NO_CONFIDENCE)
    assert out["options"] == [] and set(out["lines"].values()) == {None} and len(out["all"]) == 2, json.dumps(out)


# The install label: the browser's offer comes after the page has drawn. The page driver blocks the browser's own offer unless
# asked not to (block_install=False); the script sends the event itself.
ONLY_MINE = "addEventListener('beforeinstallprompt', (e) => { if (!e.mine) e.stopImmediatePropagation(); }, true);"     # the test's own offer only
INSTALL_LIVE = """
const label = () => (innerWidth <= 600 ? text($(".more__name", $(".more [data-install]"))) : text($("[data-install-label]")));
if (innerWidth <= 600) { $(".nav__more").click(); await until(() => $(".more [data-install]"), "the More sheet"); }
else { location.hash = "#settings"; await until(() => $("[data-install-label]"), "the Settings page"); }
const out = { before: label() };
const offer = new Event("beforeinstallprompt", { cancelable: true }); offer.mine = true;
window.dispatchEvent(offer);
await until(() => label() === "Install app", "the label to change");
out.offered = label();
window.dispatchEvent(new Event("appinstalled"));
await until(() => !$("[data-install]") && !$("[data-install-label]"), "the install buttons to go");
out.gone = true;
return out;
"""


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
def test_the_install_label_changes_when_the_browser_offers_and_the_buttons_go_when_installed(served_web, tmp_path, width):
    out = _drive(served_web.url, tmp_path, INSTALL_LIVE, width, "light", None, ONLY_MINE, block_install=False)
    assert out == {"before": "Add to Home Screen", "offered": "Install app", "gone": True}, json.dumps(out)


# The warning badge on Printers: a printer with an alert, or one whose state needs a look (a refused key), shows it; calm ones do not.
class CalmKit(PrintersKit):
    def __init__(self):
        super().__init__()
        self.status["hms"] = []


class RefusedKit(CalmKit):
    def get(self, path):
        out = super().get(path)
        if path == "/api/printers":
            out["printers"][1]["state"] = "unauthorized"        # the Klipper printer's key was refused
        return out


KITS = {"alert": PrintersKit, "refused": RefusedKit, "calm": CalmKit}


@pytest.fixture(params=tuple(KITS))
def served_look(request, tmp_path, monkeypatch, spoolman_url):
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, KITS[request.param])
    try:
        yield SimpleNamespace(url=running.url + "/intake", kind=request.param)
    finally:
        running.stop()


# every answer of a printer's state is counted: a calm Hub is read for its alerts before the script says "no badge"
COUNT_STATES = """
window.__states = 0;
{
  const real = window.fetch;
  window.fetch = (u, o) => (/\\/api\\/printers\\/[^/?]+\\/state/.test(String(u)) ? real(u, o).finally(() => { window.__states++; }) : real(u, o));
}
"""
PRINTERS_BADGE = """
const nav = () => $('.nav__item[href="#printers"]');
await until(() => window.__states >= 2 || (nav() && nav().querySelector(".nav__badge--warn")), "the Printers badge to be decided");
await sleep(300);
const badge = nav().querySelector(".nav__badge--warn");
return { badge: !!badge, name: nav().getAttribute("aria-label"), hidden: badge ? badge.getAttribute("aria-hidden") : null,
         shape: badge ? !!badge.querySelector("svg") : null, add: !!$('.nav__item[href="#add"]') };
"""


@pytest.mark.parametrize("width", [375, 1280])
def test_the_printers_destination_shows_a_warning_badge_when_a_printer_needs_a_look(served_look, tmp_path, width):
    out = _drive(served_look.url, tmp_path, PRINTERS_BADGE, width, "light", None, COUNT_STATES)
    if served_look.kind == "calm":
        assert out["badge"] is False and out["name"] is None, json.dumps(out)
    else:
        assert out["badge"] and out["name"] == "Printers, needs a look" and out["hidden"] == "true" and out["shape"], json.dumps(out)


# The watch reads the printers again every 15 s; the page's interval is made 150 ms and every answer of the list takes 600 ms, so a slow
# round is still running when the next tick comes. At most one request may be in flight, and the next round starts after the slow one ends.
FAST_WATCH = """
{ const real = window.setInterval; window.setInterval = (f, ms) => real(f, ms === 15000 ? 150 : ms); }
window.__rounds = [];
{
  const real = window.fetch; let open = 0;
  window.__peak = 0;
  window.fetch = (u, o) => {
    if (!new URL(String(u), location.href).pathname.endsWith("/api/printers")) return real(u, o);
    window.__rounds.push("start"); open++; window.__peak = Math.max(window.__peak, open);
    return real(u, o).then((r) => new Promise((done) => setTimeout(() => done(r), 600))).finally(() => { open--; window.__rounds.push("end"); });
  };
}
"""
SLOW_ROUNDS = """
const n = (w) => window.__rounds.filter((e) => e === w).length;
await until(() => n("end") >= 2 && n("start") >= 3, "three rounds", 9000);
return { log: window.__rounds.slice(0, 4), peak: window.__peak };
"""


@pytest.mark.parametrize("served_look", ["calm"], indirect=True)
def test_a_slow_printers_round_does_not_overlap_the_next_one(served_look, tmp_path):
    out = _drive(served_look.url, tmp_path, SLOW_ROUNDS, 375, "light", None, FAST_WATCH)
    assert out["peak"] == 1, json.dumps(out)                                          # never two requests at once
    assert out["log"] == ["start", "end", "start", "end"], json.dumps(out)            # the next round starts after the slow one ends


@pytest.mark.parametrize("width", [375, 820])
def test_the_page_audit_passes_with_the_printers_badge_showing(served_printers, width):
    run = _run("--url", served_printers, "--views", "#add,#printers", "--widths", str(width), "--settle", "1500")
    assert run.returncode == 0, run.stdout + run.stderr
    assert json.loads(run.stdout)["failing"] == 0


# Filament used on a printer's page: By month as bars from tablet width, the CSV range menu, the toggle that says "Last 7 days".
# The page's clock starts at this day in the browser and then runs on (the new cases name no real-time month; nothing that reads Date waits for a clock that
# stands still): the months of the fake kit are counted back from this day.
# FK_C2_FROZEN (yyyy-mm-dd) moves it, to prove the cases do not depend on the calendar.
FROZEN = tuple(int(x) for x in os.environ.get("FK_C2_FROZEN", "2027-03-10").split("-"))
FREEZE_JS = """
{
  const Real = Date, origin = Real.UTC(__Y__, __M__ - 1, __D__, 12), p0 = performance.now(), now = () => origin + Math.round(performance.now() - p0);
  class Frozen extends Real { constructor(...a) { if (a.length) super(...a); else super(now()); } static now() { return now(); } }
  window.Date = Frozen;
}
""".replace("__Y__", str(FROZEN[0])).replace("__M__", str(FROZEN[1])).replace("__D__", str(FROZEN[2]))


def _ago(n: int) -> str:
    """The month n months before the frozen day, as the Hub writes it (yyyy-mm)."""
    i = FROZEN[0] * 12 + FROZEN[1] - 1 - n
    return f"{i // 12}-{i % 12 + 1:02d}"


class MonthsKit(PrintersKit):
    """PrintersKit that also answers `usage?by=month` (newest month first; counted back from the frozen day; a month with nothing between; example data only)."""

    def get(self, path):
        if path.startswith(f"/api/printers/{SERIAL}/usage") and "by=month" in path:
            return {"months": [
                {"month": _ago(0), "grams": 1840.0, "prints": 9, "unfinished_prints": 1, "top_material": "PETG"},
                {"month": _ago(1), "grams": 640.0, "prints": 4, "unfinished_prints": 0, "top_material": "PLA"},
                {"month": _ago(4), "grams": 212.5, "prints": 2, "unfinished_prints": 0, "top_material": "ABS"},
                {"month": _ago(10), "grams": 95.0, "prints": 1, "unfinished_prints": 0, "top_material": "PLA"}]}
        return super().get(path)


@pytest.fixture
def served_months(tmp_path, monkeypatch, spoolman_url):
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, MonthsKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


class UncertainKit(PrintersKit):
    """PrintersKit with an older deduction nobody can judge."""

    def get(self, path):
        got = super().get(path)
        if path.startswith(f"/api/printers/{SERIAL}/usage"):
            got["entries"].append({"id": "u9", "at": "2026-10-01T10:00:00", "job": "Lid", "slot": "A2", "grams": 9.6, "spool_id": 7, "undone": False,
                                   "spool": {"id": 7, "vendor": "Polymaker", "name": "PolyTerra PLA"},
                                   "error": "deduction_uncertain", "attempt": 1})
        return got


@pytest.fixture
def served_uncertain(tmp_path, monkeypatch, spoolman_url):
    running = _serve_printers(tmp_path, monkeypatch, spoolman_url, UncertainKit)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


USED_OPEN = """
const log = [];
document.addEventListener("click", (e) => { const a = e.target.closest && e.target.closest("a[download]"); if (a) { log.push(a.getAttribute("href")); e.preventDefault(); } }, true);
location.hash = "#printers/__SERIAL__";
const all = (s) => [...document.querySelectorAll(s)];
const waitFor = async (look, what, ms = 8000) => { const t0 = performance.now(); for (;;) { const v = look(); if (v) return v; if (performance.now() - t0 > ms) throw new Error("waited for " + what); await sleep(50); } };
const toggle = () => $('[data-action="usage-by-month"]');
await waitFor(() => toggle() && $(".pused__row"), "the filament used list");
"""
USED_CSV = """
const out = { list: { toggle: text(toggle()), caption: $(".printer__days") && !$(".printer__days").hidden ? text($(".printer__days")) : null }, files: [] };
const more = () => $('[data-action="usage-more"]');
out.more = more().getAttribute("aria-label");
for (const days of [7, 30, 365]) {
  more().click();
  await waitFor(() => $(".menu"), "the menu");
  if (days === 7) out.menu = { heading: text($(".menu__heading")), items: all(".menu__item").map(text), icons: all(".menu__item use").length };
  const was = log.length;
  $('.menu__item[data-action="download-csv-' + days + '"]').click();
  await waitFor(() => log.length > was && !$(".menu"), "the download of " + days);
}
out.files = log.slice();
return out;
"""
USED_TOGGLE = """
const out = { before: text(toggle()), caption: $(".printer__days") && !$(".printer__days").hidden ? text($(".printer__days")) : null };
toggle().click();
await waitFor(() => $(".pused__months") || $(".pused__bar ~ p.muted"), "the months");
out.during = text(toggle());
out.captionDuring = $(".printer__days") && !$(".printer__days").hidden ? text($(".printer__days")) : null;
toggle().click();
await waitFor(() => $(".pused__row"), "the list again");
out.after = text(toggle());
out.captionAfter = $(".printer__days") && !$(".printer__days").hidden ? text($(".printer__days")) : null;
return out;
"""
USED_BARS = """
toggle().click();
await waitFor(() => $(".pused__months"), "the months");
const out = { toggle: text(toggle()), svg: !!$("svg.pused__chart"), sideways: document.documentElement.scrollWidth > document.documentElement.clientWidth };
const table = $(".pused__months"), show = () => $('[data-action="usage-table"]');
out.rows = all(".pused__months tbody tr").length;
out.tableShown = !table.hidden && table.getBoundingClientRect().height > 0;
out.button = show() ? { text: text(show()), expanded: show().getAttribute("aria-expanded"), controls: show().getAttribute("aria-controls") === table.id, height: Math.round(show().getBoundingClientRect().height), like: Math.round(toggle().getBoundingClientRect().height) } : null;
if (out.svg) {
  const svg = $("svg.pused__chart"), cap = $("figcaption");
  out.role = svg.getAttribute("role"); out.named = svg.getAttribute("aria-labelledby") === cap.id; out.caption = text(cap);
  out.months = all("g.pused__bar-month").map((g) => g.dataset.month);
  out.values = all("g.pused__bar-month text.mono").map(text);
  out.heights = all("g.pused__bar-month rect").map((r) => Number(r.getAttribute("height")));
  out.hidden = all("g.pused__bar-month").every((g) => g.getAttribute("aria-hidden") === "true");
  out.years = all("g.pused__bar-month text:not(.mono)").map(text).filter((s) => /^[0-9]{4}$/.test(s));
  const probe = document.createElement("i"); probe.style.color = "var(--accent)"; document.body.append(probe);
  out.fillIsAccent = getComputedStyle($("g.pused__bar-month rect")).fill === getComputedStyle(probe).color; probe.remove();
  const boxes = all("g.pused__bar-month text.mono").map((t) => t.getBoundingClientRect());
  out.overlaps = boxes.flatMap((a, i) => boxes.slice(i + 1).filter((b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5)).length;
  out.small = Math.min(...all("g.pused__bar-month text").map((t) => parseFloat(getComputedStyle(t).fontSize) * (svg.getBoundingClientRect().width / svg.viewBox.baseVal.width)));
  out.box = Math.round(svg.getBoundingClientRect().width);
  show().click();
  out.hiddenAfter = { text: text(show()), expanded: show().getAttribute("aria-expanded"), table: table.hidden };
  show().click();
  out.reopened = { text: text(show()), expanded: show().getAttribute("aria-expanded"), table: !table.hidden };
}
return out;
"""
# Answers "Not taken off" on the uncertain row and reads the list after it.
USED_SETTLE = """
const out = { first: text($(".pused__row")), buttons: all(".pused__settle .btn").map(text),
  sideways: document.documentElement.scrollWidth > document.documentElement.clientWidth };
const realFetch = window.fetch.bind(window), sent = [];
const json = (data) => new Response(JSON.stringify(data), { status: 200, headers: { "Content-Type": "application/json" } });
window.fetch = async (url, init) => {                  // the test server's address may not write: the answer is given here
  if (String(url).endsWith("/settle")) { sent.push([String(url).split("/api/")[1], JSON.parse(init.body)]); return json({ entry: { id: "u9" } }); }
  const r = await realFetch(url, init);
  if (!sent.length || !String(url).includes("/usage?days=")) return r;
  const d = await r.json();
  for (const e of d.entries) if (e.id === "u9") { e.error = undefined; e.attempt = undefined; }
  return json(d);
};
$('[data-action="settle-not-taken"]').click();
const dialog = await waitFor(() => $("dialog[open]"), "the question");
out.body = text(dialog.querySelector(".dialog__text"));
dialog.querySelector('[data-action="confirm"]').click();
await waitFor(() => !$(".pused__settle") && $(".pused__row .result__text"), "the settled list with its line");
out.sent = sent; out.row = text(all(".pused__row").at(-1));
return out;
"""
USED_AUDIT = "const found = " + (ROOT / "tests" / "page_audit.js").read_text(encoding="utf-8").rstrip().rstrip(";") + ";"
USED_AUDITED = """
toggle().click();
await waitFor(() => $(".pused__months"), "the months");
await sleep(600);
__AUDIT__
return { findings: (found || []).filter((f) => /pused|usage-|Show as table|Hide the table|Last 7 days|By month|filament used/i.test(JSON.stringify(f))), all: (found || []).length };
""".replace("__AUDIT__", USED_AUDIT)


def _used(url, tmp_path, tail: str, width: int) -> dict:
    return _drive(url, tmp_path, USED_OPEN.replace("__SERIAL__", SERIAL) + tail, width, "light", None, FREEZE_JS, block_install=True, timeout=150)


@pytest.mark.parametrize("width", [375, 820])
def test_by_month_on_a_printer_is_drawn_as_bars_from_tablet_width_and_as_a_table_alone_on_a_phone(served_months, tmp_path, width):
    """The design's Monthly bars and Filament used: bars (SVG, the value in words above each, the month under it, the table open under them with 'Hide the table')
    at tablet width and up; on a phone the table alone, no chart and no button."""
    out = _used(served_months, tmp_path, USED_BARS, width)
    assert out["rows"] == 4 and out["tableShown"] and not out["sideways"], json.dumps(out)
    if width <= 600:
        assert not out["svg"] and out["button"] is None, json.dumps(out)
        return
    assert out["svg"] and out["role"] == "img" and out["named"] and out["hidden"], json.dumps(out)
    assert out["months"] == [_ago(11 - i) for i in range(12)], json.dumps(out)       # the 12 months ending with the frozen day's, oldest on the left
    values = dict(zip(out["months"], out["values"]))
    assert values[_ago(0)] == "1.84 kg" and values[_ago(1)] == "640 g" and values[_ago(4)] == "213 g" and values[_ago(2)] == "0 g" and values[_ago(10)] == "95 g", json.dumps(out)
    heights = dict(zip(out["months"], out["heights"]))
    assert heights[_ago(0)] > heights[_ago(1)] > heights[_ago(4)] > heights[_ago(10)] > heights[_ago(2)] and heights[_ago(2)] == 2, json.dumps(out)   # a month with nothing is a flat tick
    newest = calendar.month_name[int(_ago(0)[5:])]
    assert out["caption"] == f"Filament used per month in the last 12 months. The most was in {newest}: 1.84 kg.", json.dumps(out)
    assert out["fillIsAccent"] and out["overlaps"] == 0 and out["small"] >= 8, json.dumps(out)
    assert out["years"] == [m[:4] for i, m in enumerate(out["months"]) if i == 0 or m.endswith("-01")], json.dumps(out)     # the year stands on the first bar and on each January
    assert (out["button"]["text"], out["button"]["expanded"], out["button"]["controls"]) == ("Hide the table", "true", True), json.dumps(out)
    assert out["button"]["height"] == out["button"]["like"] >= 40, json.dumps(out)          # as tall as the By month button beside it
    assert out["hiddenAfter"] == {"text": "Show as table", "expanded": "false", "table": True}, json.dumps(out)
    assert out["reopened"] == {"text": "Hide the table", "expanded": "true", "table": True}, json.dumps(out)


@pytest.mark.parametrize("width", [375, 820])
def test_an_uncertain_deduction_comes_first_and_is_settled_by_the_owners_answer(served_uncertain, tmp_path, width):
    out = _used(served_uncertain, tmp_path, USED_SETTLE, width)
    assert "Lid" in out["first"] and "not known whether this was taken off the spool" in out["first"], json.dumps(out)
    assert out["buttons"] == ["Taken off", "Not taken off"] and not out["sideways"], json.dumps(out)
    assert out["body"].startswith("Are the 9.6 g still on spool 7? (Lid, A2, "), json.dumps(out)
    assert out["sent"] == [[f"printers/{SERIAL}/usage/u9/settle", {"taken_off": False, "attempt": 1}]], json.dumps(out)
    assert "Lid" in out["row"] and "9.6 g taken off spool 7." in out["row"], json.dumps(out)


@pytest.mark.parametrize("width", [375, 820])
def test_the_usage_download_offers_the_three_ranges_in_a_menu(served_months, tmp_path, width):
    """The web app's Filament used: the icon button 'More actions' holds 'Download as CSV' with Last 7 days, Last 30 days and Last 12 months; each asks the twin for that range."""
    out = _used(served_months, tmp_path, USED_CSV, width)
    assert out["more"] == "More actions for filament used", json.dumps(out)
    assert out["menu"]["heading"] == "Download as CSV" and out["menu"]["items"] == ["Last 7 days", "Last 30 days", "Last 12 months"], json.dumps(out)
    assert [f.split("/api/")[1] for f in out["files"]] == [f"export/usage.csv?printer={SERIAL}&days={d}" for d in (7, 30, 365)], json.dumps(out)


@pytest.mark.parametrize("width", [375, 820])
def test_the_by_month_button_reads_last_7_days_while_the_months_show(served_months, tmp_path, width):
    """The web app's Filament used: 'By month' (which then reads 'Last 7 days'); the list's own caption 'Last 7 days' is not shown over the months."""
    out = _used(served_months, tmp_path, USED_TOGGLE, width)
    assert out == {"before": "By month", "caption": "Last 7 days", "during": "Last 7 days", "captionDuring": None,
                   "after": "By month", "captionAfter": "Last 7 days"}, json.dumps(out)


@pytest.mark.parametrize("width", [375, 820])
def test_the_page_audit_passes_on_a_printer_showing_by_month(served_months, tmp_path, width):
    out = _used(served_months, tmp_path, USED_AUDITED, width)
    assert out["findings"] == [], json.dumps(out)


def test_web_app_proxy_502_and_30s_timeout_mark_offline_and_use_common_timeout(served_months, tmp_path):
    script = """
    const realFetch = window.fetch.bind(window);
    const realST = window.setTimeout.bind(window);
    const poll = async (fn, msg) => {
      const end = Date.now() + 10000;
      while (Date.now() < end) { if (fn()) return; await sleep(50); }
      throw new Error(msg + " :: " + document.body.innerText.slice(0, 400));
    };
    let mode = "502";
    window.fetch = (u, o) => {
      if (String(u).includes("/api/vendors")) {
        if (mode === "502") return Promise.resolve(new Response("<html>502 Bad Gateway</html>", { status: 502 }));
        if (mode === "timeout") return new Promise((_, rej) => {
          if (o && o.signal) o.signal.addEventListener("abort", () => rej(new DOMException("Aborted", "AbortError")));
        });
      }
      return realFetch(u, o);
    };
    let e502 = null;
    try { await api("vendors"); } catch (e) { e502 = e; }
    await poll(() => document.querySelector(".offline-banner"), "502 offline banner");
    const banner502 = !!document.querySelector(".offline-banner");   // read right after the poll: a later answer from the Hub removes the banner
    const msg502 = says(e502);
    mode = "timeout";
    window.setTimeout = (fn, ms, ...a) => (ms === 30000 ? realST(fn, 1, ...a) : realST(fn, ms, ...a));
    let eTo = null;
    try { await api("vendors"); } catch (e) { eTo = e; }
    const msgTo = says(eTo);
    return {
      e502: { unreachable: !!e502?.unreachable, status: e502?.status, msg: msg502, banner: banner502 },
      eTo: { timeout: !!eTo?.timeout, unreachable: !!eTo?.unreachable, msg: msgTo },
    };
    """
    out = _drive(served_months, tmp_path, script, 375, "light", None, FREEZE_JS, block_install=True, timeout=150)
    assert out["e502"]["unreachable"] and out["e502"]["status"] == 502 and out["e502"]["banner"], json.dumps(out)
    assert "Cannot reach the Hub" in out["e502"]["msg"], json.dumps(out)
    assert out["eTo"]["timeout"] and out["eTo"]["unreachable"], json.dumps(out)
    assert out["eTo"]["msg"] == "The Hub did not answer in 30 s.", json.dumps(out)


def test_web_app_return_printer_notified_false_and_history_thumbnails_use_thumb_query(served_months, tmp_path):
    script = """
    const realFetch = window.fetch.bind(window);
    const poll = async (fn, msg) => {
      const end = Date.now() + 10000;
      while (Date.now() < end) { if (fn()) return; await sleep(50); }
      throw new Error(msg + " :: " + document.body.innerText.slice(0, 400));
    };
    const hdr = { "Content-Type": "application/json" };
    window.fetch = (u, o) => {
      const s = String(u);
      if (s.includes("/api/spools/7/return")) {
        return Promise.resolve(new Response(JSON.stringify({
          spool: { id: 7, location: "Rack 1", view: { location: "Rack 1" } },
          printer_notified: false,
        }), { status: 200, headers: hdr }));
      }
      if (s.includes("/api/history")) {
        return Promise.resolve(new Response(JSON.stringify({
          records: [{ id: "rec-1", at: "2026-11-22T12:00:00Z", photos: 1,
                      spools: [{ vendor: "SUNLU", name: "PLA Black", material: "PLA", color_hex: "111111" }] }],
          keep: 20, photo_bytes: 1024,
        }), { status: 200, headers: hdr }));
      }
      return realFetch(u, o);
    };
    const ret = await returnSpool(7);
    document.querySelector('a[href="#recent"]').click();
    await poll(() => document.querySelector(".thumb__img"), "history thumb img");
    const thumbSrc = document.querySelector(".thumb__img").getAttribute("src");
    return { text: ret.text, thumbSrc };
    """
    out = _drive(served_months, tmp_path, script, 375, "light", None, FREEZE_JS, block_install=True, timeout=150)
    assert "The printer could not be told to clear its slot." in out["text"], json.dumps(out)
    assert out["thumbSrc"].endswith("/photos/1?thumb=1"), json.dumps(out)


# ---- a printer's page over the answer a real Hub gives (temps are an object of nozzles, bed and chamber, not a list) ----
class HubAnswerKit(PrintersKit):
    """PrintersKit whose one printer is answered by the Hub API itself, from a real H2D report."""

    def __init__(self):
        super().__init__()
        registry.upsert(registry.Printer(SERIAL, "H2D", "O1D", "10.0.0.1", "12345678", True))
        report = json.loads((ROOT / "server" / "tests" / "data" / "h2d_pushall.json").read_text(encoding="utf-8"))["print"]
        held = bridge_status.summarize(report, [], printer_name="H2D", model="O1D")
        manager = SimpleNamespace(state=lambda serial: "connected", status=lambda serial: held)
        pairing.make_cert("fkhost", [], config.paths().etc)
        client = TestClient(create_app(object(), printers=manager))
        answer = client.get(f"/api/printers/{SERIAL}", headers={"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)})
        assert answer.status_code == 200, answer.text
        self.hub_answer = answer.json()      # what GET /api/printers/{serial} really says

    def get(self, path):
        if path == f"/api/printers/{SERIAL}":
            return self.hub_answer
        return super().get(path)


# waits for the slot rows of a printer's page, then says how many there are and what the temperature line reads
PRINTER_PAGE = r"""const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
for (let i = 0; i < 150 && !document.querySelector(".pslot"); i++) await sleep(100);
const temps = document.querySelector(".printer__temps");
return { slots: document.querySelectorAll(".pslot").length, temps: temps ? temps.textContent : null };
"""


@pytest.mark.parametrize("served_printers", [HubAnswerKit], indirect=True)
def test_a_printers_page_shows_temperatures_and_slots_from_a_real_hub_answer(served_printers, tmp_path):
    page = _page_drive(f"{served_printers}#printers/{SERIAL}", tmp_path, PRINTER_PAGE, 1280)
    assert page["slots"] > 0
    assert page["temps"].count("Nozzle") == 2 and "Bed" in page["temps"] and "undefined" not in page["temps"]


class SensorEmptyKit(PrintersKit):
    """PrintersKit with a spool set on A1 whose filament sensor reads empty."""

    def __init__(self):
        super().__init__()
        self.status["ams"][0]["slots"][0].update(present=None, sensor_empty=True)


@pytest.mark.parametrize("served_printers", [SensorEmptyKit], indirect=True)
def test_a_slot_whose_sensor_reads_empty_still_shows_its_spool(served_printers, tmp_path):
    script = PRINTER_PAGE.replace("return {", 'return { first: document.querySelector(".pslot").innerText, ')
    first = _page_drive(f"{served_printers}#printers/{SERIAL}", tmp_path, script, 1280)["first"]
    assert "PolyTerra PLA Charcoal Black" in first and "612" in first and "Sensor reads empty" in first
